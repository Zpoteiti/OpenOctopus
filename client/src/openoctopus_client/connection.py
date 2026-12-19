from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform
import random
import signal
import stat
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from uuid import UUID

import httpx
from pydantic import ValidationError
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from openoctopus_client import __version__
from openoctopus_client.config import ClientConfiguration
from openoctopus_client.core_channel import (
    BrowserRequestMessage,
    CoreFailureCode,
    CoreState,
    StatusEventMessage,
)
from openoctopus_client.exec_sessions import ExecPolicy, ExecSessionManager
from openoctopus_client.mcp.connections import DeviceConnectionManager
from openoctopus_client.mcp.supervisor import McpInvocationLease, McpSupervisor
from openoctopus_client.process import ShellInventory, discover_shells
from openoctopus_client.protocol import (
    EXEC_TOOL_NAMES,
    ConfigApplied,
    ConfigAppliedAck,
    ConfigUpdate,
    ConfigValidate,
    ConfigValidateCancel,
    ConfigValidateResult,
    DeviceConfig,
    ErrorFrame,
    ExecExited,
    Hello,
    HelloAck,
    McpConnectionAction,
    PersistedMcpCatalog,
    Ping,
    Pong,
    ProtocolError,
    RegisterMcpAck,
    ShellMetadata,
    ToolCall,
    ToolResult,
    TransferTicket,
    decode_server_frame,
    encode_frame,
)
from openoctopus_client.tools import ClientToolDispatcher, ToolOutput
from openoctopus_client.tools.common import ToolFailure, fail
from openoctopus_client.tools.directory_jobs import (
    DirectoryJobManager,
    DirectoryLifecycleCredits,
)
from openoctopus_client.tools.exec import ExecManager, ExecToolDispatcher
from openoctopus_client.tools.locks import PathLocks
from openoctopus_client.tools.workspace_rest import (
    DIRECTORY_WORKSPACE_OPERATIONS,
    INTERNAL_WORKSPACE_ACTION,
)
from openoctopus_client.transfer import (
    MAX_ACTIVE_TRANSFER_SLOTS,
    TRANSFER_IDLE_TIMEOUT_SECONDS,
    DirectoryTransferHooks,
    TransferConfigSnapshot,
    TransferManager,
)
from openoctopus_client.transfer_admission import (
    LocalTransferAdmission,
    LocalTransferDrainRegistry,
)
from openoctopus_client.writer import SerializedWriter, TextWebSocket, WriterOverflowError

LOGGER = logging.getLogger(__name__)
_TOOL_QUEUE_MAX = 64
_TOOL_QUEUE_BYTES_MAX = 32 * 1024 * 1024
_DIRECTORY_CONTROL_QUEUE_MAX = 8
_SHUTDOWN_GRACE_SECONDS = 2.0
_SHUTDOWN_WATCHDOG_SECONDS = 15.0
_HELLO_ACK_TIMEOUT_SECONDS = 10.0
_INBOUND_IDLE_TIMEOUT_SECONDS = 90.0
_ONLINE_STABLE_SECONDS = 30.0
_EXEC_EXIT_PENDING_MAX = 32
_SOURCE_DIRECTORY_OPERATIONS = frozenset(
    {
        "transfer_source_probe_start",
        "transfer_source_probe_status",
        "transfer_source_probe_page",
        "transfer_source_probe_hold",
        "transfer_source_probe_cancel",
        "transfer_source_probe_release",
        "transfer_directory_authorize_source_child",
        "transfer_source_cleanup",
    }
)


class _RetryableProtocolError(ProtocolError):
    """A protocol/liveness timeout that a fresh connection may resolve."""


class ClosableWebSocket(TextWebSocket, Protocol):
    async def recv(self) -> str | bytes | None: ...

    async def close(self, code: int, reason: str) -> None: ...


class LocalToolDispatcher(Protocol):
    async def execute(self, name: str, args: dict[str, Any]) -> ToolOutput: ...


class ToolDispatcher(Protocol):
    async def execute_call(self, call: ToolCall) -> ToolOutput: ...


class _RuntimeExecManager(ExecManager, Protocol):
    async def apply_policy(self, policy: ExecPolicy) -> None: ...

    async def shutdown(self) -> bool: ...


_QueuedToolDispatcher = ToolDispatcher | LocalToolDispatcher


# Mirrors the server-side CLIENT_FILE_MUTATIONS set for the second defense line.
_CLIENT_FILE_MUTATIONS = frozenset(
    {
        "write_file",
        "edit_file",
        "apply_patch",
        "delete_file",
        "delete_folder",
        "notebook_edit",
    }
)


class _DeviceToolDispatcher:
    """Combine existing local tools with the policy-bound exec tools.

    Enforces the M5 per-device capability switches locally as a second defense
    line; the server already hard-gates every dispatch.
    """

    def __init__(
        self,
        local: LocalToolDispatcher,
        exec_tools: ExecToolDispatcher,
        *,
        allow_exec: bool = True,
        allow_file_write: bool = True,
        allow_web_fetch: bool = True,
    ) -> None:
        self._local = local
        self._exec_tools = exec_tools
        self._allow_exec = allow_exec
        self._allow_file_write = allow_file_write
        self._allow_web_fetch = allow_web_fetch

    async def execute_call(self, call: ToolCall) -> ToolOutput:
        if call.name in EXEC_TOOL_NAMES:
            if not self._allow_exec and call.name in {"exec", "write_stdin"}:
                return fail(
                    "device_capability_disabled",
                    f"'{call.name}' is disabled on this device by its capability switches",
                )
            return await self._exec_tools.execute(
                call.name,
                call.args,
                chat_session_id=call.chat_session_id,
            )
        if call.name == "web_fetch" and not self._allow_web_fetch:
            return fail(
                "device_capability_disabled",
                "'web_fetch' is disabled on this device by its capability switches",
            )
        if call.name in _CLIENT_FILE_MUTATIONS and not self._allow_file_write:
            return fail(
                "device_capability_disabled",
                f"'{call.name}' is disabled on this device by its capability switches",
            )
        return await self._local.execute(call.name, call.args)

    def has_pending_blocking(self) -> bool:
        return _dispatcher_has_pending_blocking(self._local)

    async def wait_for_pending_blocking(self) -> None:
        await _wait_for_dispatcher_blocking(self._local)


class _McpToolDispatcher:
    def __init__(self, supervisor: McpSupervisor) -> None:
        self._supervisor = supervisor

    async def execute_call(self, call: ToolCall) -> ToolOutput:
        return await self._supervisor.invoke(call)

    def reserve_invocation(self, call: ToolCall) -> McpInvocationLease:
        return self._supervisor.reserve_invocation(call)


class _RetryableConfigError(RuntimeError):
    """A local device configuration could not be prepared safely."""


class _ConfigBoundDispatcher:
    """Bind a tool call to the configuration generation visible on receipt."""

    def __init__(self, prepared: asyncio.Task[_PreparedConfig]) -> None:
        self._prepared = prepared
        self._resolved: ToolDispatcher | None = None

    async def execute_call(self, call: ToolCall) -> ToolOutput:
        dispatcher = (await asyncio.shield(self._prepared)).dispatcher
        self._resolved = dispatcher
        return await dispatcher.execute_call(call)

    def has_pending_blocking(self) -> bool:
        return self._resolved is not None and _dispatcher_has_pending_blocking(self._resolved)

    async def wait_for_pending_blocking(self) -> None:
        if self._resolved is not None:
            await _wait_for_dispatcher_blocking(self._resolved)


@dataclass(frozen=True)
class _PreparedConfig:
    workspace: Path
    dispatcher: ToolDispatcher
    config: DeviceConfig
    device_name: str


@dataclass(frozen=True)
class _PreparedConfigCandidate:
    workspace: Path
    dispatcher: LocalToolDispatcher
    config: DeviceConfig
    device_name: str


@dataclass(frozen=True)
class _QueuedToolCall:
    call: ToolCall
    dispatcher: _QueuedToolDispatcher
    retained_bytes: int
    mcp_invocation: McpInvocationLease | None = None


class _ToolWorker:
    def __init__(self, runtime: ClientRuntime, writer: SerializedWriter) -> None:
        self._runtime = runtime
        self._writer = writer
        self._queue: asyncio.Queue[_QueuedToolCall] = asyncio.Queue(maxsize=_TOOL_QUEUE_MAX)
        self._retained_bytes = 0
        self._active = False
        self._failed: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._dispatchers: list[_QueuedToolDispatcher] = []
        self._task = asyncio.create_task(self._run())

    @property
    def failed(self) -> asyncio.Future[None]:
        return self._failed

    def enqueue(self, call: ToolCall, dispatcher: _QueuedToolDispatcher) -> bool:
        retained_bytes = len(call.model_dump_json().encode("utf-8")) + call.max_result_bytes
        if (
            (call.name in EXEC_TOOL_NAMES and (self._active or not self._queue.empty()))
            or self._queue.full()
            or (self._retained_bytes + retained_bytes > _TOOL_QUEUE_BYTES_MAX)
        ):
            return False
        if not any(item is dispatcher for item in self._dispatchers):
            self._dispatchers.append(dispatcher)
        mcp_invocation = (
            dispatcher.reserve_invocation(call)
            if isinstance(dispatcher, _McpToolDispatcher)
            else None
        )
        self._queue.put_nowait(
            _QueuedToolCall(
                call=call,
                dispatcher=dispatcher,
                retained_bytes=retained_bytes,
                mcp_invocation=mcp_invocation,
            )
        )
        self._retained_bytes += retained_bytes
        return True

    async def stop(self, *, timeout: float | None = None) -> bool:
        self._task.cancel()
        stopped = False
        if timeout is None:
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except BaseException:
                # The worker's failure is reported through ``self.failed``;
                # stopping an already-failed worker must still release the
                # connection resources that own it.
                pass
            stopped = True
        else:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout)
                stopped = True
            except asyncio.CancelledError:
                # Cancellation is the normal successful terminal state after
                # ``self._task.cancel()``.
                stopped = True
            except TimeoutError:
                # A filesystem syscall running in a worker thread cannot be
                # cancelled.  The process watchdog bounds the remaining
                # shutdown instead of waiting for that thread indefinitely.
                pass
            except BaseException:
                # A failed worker is already stopped.  Its exception is
                # surfaced by ``worker_failure_task`` and must not abort the
                # cleanup path a second time.
                stopped = True
        if stopped:
            if timeout is None:
                await asyncio.gather(
                    *(
                        _wait_for_dispatcher_blocking(dispatcher)
                        for dispatcher in self._dispatchers
                    ),
                    return_exceptions=True,
                )
            stopped = not any(
                _dispatcher_has_pending_blocking(dispatcher) for dispatcher in self._dispatchers
            )
        while not self._queue.empty():
            request = self._queue.get_nowait()
            if request.mcp_invocation is not None:
                request.mcp_invocation.release()
            self._retained_bytes -= request.retained_bytes
            self._queue.task_done()
        return stopped

    async def _run(self) -> None:
        try:
            while True:
                request = await self._queue.get()
                self._active = True
                try:
                    if request.mcp_invocation is not None:
                        invocation = self._runtime._start_mcp_tool(
                            request.call,
                            request.mcp_invocation,
                        )
                        result = await asyncio.shield(invocation)
                    else:
                        result = await self._runtime._run_tool(request.call, request.dispatcher)
                    self._writer.enqueue_normal(encode_frame(result))
                    await _wait_for_dispatcher_blocking(request.dispatcher)
                finally:
                    self._active = False
                    self._retained_bytes -= request.retained_bytes
                    self._queue.task_done()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if not self._failed.done():
                self._failed.set_exception(exc)
            raise


@dataclass(frozen=True)
class _QueuedDirectoryCall:
    call: ToolCall
    manager: DirectoryJobManager


class _DirectoryControlWorker:
    """Run bounded directory lifecycle controls independently of ordinary tools."""

    def __init__(self, runtime: ClientRuntime, writer: SerializedWriter) -> None:
        self._runtime = runtime
        self._writer = writer
        self._queue: asyncio.Queue[_QueuedDirectoryCall] = asyncio.Queue(
            maxsize=_DIRECTORY_CONTROL_QUEUE_MAX
        )
        self._failed: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._run())

    @property
    def failed(self) -> asyncio.Future[None]:
        return self._failed

    def enqueue(self, call: ToolCall, manager: DirectoryJobManager) -> bool:
        if self._queue.full():
            return False
        self._queue.put_nowait(_QueuedDirectoryCall(call=call, manager=manager))
        return True

    async def stop(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()

    async def _run(self) -> None:
        try:
            while True:
                request = await self._queue.get()
                try:
                    result = await self._runtime._run_directory_tool(request.call, request.manager)
                    self._writer.enqueue_normal(encode_frame(result))
                finally:
                    self._queue.task_done()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if not self._failed.done():
                self._failed.set_exception(exc)
            raise


def _is_directory_tool_call(call: ToolCall) -> bool:
    operation = call.args.get("operation")
    return (
        call.mcp_route is None
        and call.name == INTERNAL_WORKSPACE_ACTION
        and isinstance(operation, str)
        and operation in DIRECTORY_WORKSPACE_OPERATIONS
    )


class ReconnectDisposition(Enum):
    RETRY = "retry"
    PERMANENT_AUTH = "permanent_auth"
    PERMANENT_CONFIG = "permanent_config"
    PERMANENT_REPLACED = "permanent_replaced"


class CloseDisposition(Enum):
    RETRY = "retry"
    SHUTDOWN = "shutdown"


class ClientRuntime:
    def __init__(
        self,
        config: ClientConfiguration,
        *,
        hello_factory: Callable[[], Hello] | None = None,
        random_value: Callable[[], float] = random.random,
        tool_dispatcher_factory: Callable[[Path, bool, list[str]], LocalToolDispatcher]
        | None = None,
        shell_inventory: ShellInventory | None = None,
        exec_session_manager: _RuntimeExecManager | None = None,
        mcp_supervisor: McpSupervisor | None = None,
        hard_exit: Callable[[int], object] = os._exit,
        status_sink: Callable[[StatusEventMessage], None] | None = None,
        browser_sink: Callable[[BrowserRequestMessage], None] | None = None,
        http_client: httpx.AsyncClient | None = None,
        inbound_idle_timeout_seconds: float | None = None,
    ) -> None:
        if inbound_idle_timeout_seconds is not None and inbound_idle_timeout_seconds <= 0:
            raise ValueError("inbound_idle_timeout_seconds must be positive")
        self._config = config
        self._inbound_idle_timeout_seconds = (
            _INBOUND_IDLE_TIMEOUT_SECONDS
            if inbound_idle_timeout_seconds is None
            else float(inbound_idle_timeout_seconds)
        )
        self._online_established_at: float | None = None
        self._http_client = http_client
        self._status_sink = status_sink
        self._terminal_reason: str = "stopped"
        self._hello_factory = hello_factory or self._new_hello
        self._random_value = random_value
        self._path_locks = PathLocks()
        self._local_transfer_admission = LocalTransferAdmission(capacity=MAX_ACTIVE_TRANSFER_SLOTS)
        self._local_transfer_drains = LocalTransferDrainRegistry()
        self._shell_inventory = shell_inventory or discover_shells()
        self._exec_sessions: _RuntimeExecManager = exec_session_manager or ExecSessionManager()
        self._exec_exit_pending: deque[ExecExited] = deque(
            maxlen=_EXEC_EXIT_PENDING_MAX
        )
        self._exec_exit_task: asyncio.Task[None] | None = None
        self._exec_writer: SerializedWriter | None = None
        self._exec_writer_ready = False
        add_on_exit = getattr(self._exec_sessions, "add_on_exit", None)
        if callable(add_on_exit):
            add_on_exit(self._on_exec_exited)
        elif hasattr(self._exec_sessions, "on_exit"):
            setattr(self._exec_sessions, "on_exit", self._on_exec_exited)
        self._exec_policy_lock = asyncio.Lock()
        self._exec_policy_key: tuple[object, ...] | None = None
        self._exec_policy: ExecPolicy | None = None
        self._exec_policy_epoch = 0
        self._exec_shutdown = False
        self._mcp_connections = DeviceConnectionManager(
            config.server_url, browser_sink=browser_sink
        )
        self._mcp_supervisor = mcp_supervisor or McpSupervisor(
            secret_transport_safe=config.server_url.startswith("https://"),
            runtime_factory=self._mcp_connections.runtime,
        )
        self._mcp_connections.supervisor = self._mcp_supervisor
        self._mcp_dispatcher = _McpToolDispatcher(self._mcp_supervisor)
        self._mcp_shutdown = False
        self._mcp_invocation_tasks: set[asyncio.Task[ToolResult]] = set()
        self._tool_dispatcher_factory = tool_dispatcher_factory or self._default_dispatcher
        self._stopping = asyncio.Event()
        self._active_config: DeviceConfig | None = None
        self._config_revision: int | None = None
        self._mcp_catalog: PersistedMcpCatalog | None = None
        self._ever_ready = False
        self._device_name: str | None = None
        self._tools: ToolDispatcher | None = None
        self._transfer_manager: TransferManager | None = None
        self._directory_lifecycle_credits = DirectoryLifecycleCredits()
        self._directory_manager: DirectoryJobManager | None = None
        self._retired_directory_managers: set[DirectoryJobManager] = set()
        self._directory_retirement_tasks: dict[DirectoryJobManager, asyncio.Task[None]] = {}
        self._config_tasks: set[asyncio.Task[Any]] = set()
        self._config_generation = 0
        self._hard_exit = hard_exit
        self._shutdown_watchdog_lock = threading.Lock()
        self._shutdown_watchdog: threading.Timer | None = None
        self._shutdown_cleanup_incomplete = False

    def request_shutdown(self) -> None:
        self._stopping.set()
        self._arm_shutdown_watchdog()

    def _on_exec_exited(self, frame: ExecExited) -> None:
        """Queue a background completion notice and deliver it when online."""

        self._exec_exit_pending.append(frame)
        self._flush_exec_exits()

    def _flush_exec_exits(self) -> None:
        writer = self._exec_writer
        if writer is None or not self._exec_writer_ready:
            return
        while self._exec_exit_pending:
            frame = self._exec_exit_pending[0]
            try:
                writer.enqueue_critical(encode_frame(frame))
            except WriterOverflowError:
                break
            self._exec_exit_pending.popleft()
        if not self._exec_exit_pending:
            return
        if self._exec_exit_task is not None and not self._exec_exit_task.done():
            return
        self._exec_exit_task = asyncio.create_task(self._drain_exec_exits(writer))

    async def _drain_exec_exits(self, writer: SerializedWriter) -> None:
        while True:
            if writer is not self._exec_writer or not self._exec_writer_ready:
                return
            if not self._exec_exit_pending:
                return
            frame = self._exec_exit_pending[0]
            try:
                writer.enqueue_critical(encode_frame(frame))
            except WriterOverflowError:
                try:
                    await writer.drain()
                except Exception:
                    return
                await asyncio.sleep(0)
                continue
            self._exec_exit_pending.popleft()

    @property
    def terminal_reason(self) -> str:
        """Why the runtime loop stopped: stopped or a permanent failure name."""

        return self._terminal_reason

    @property
    def cleanup_complete(self) -> bool:
        """Whether the last shutdown confirmed all owned cleanup."""

        return not self._shutdown_cleanup_incomplete

    def _emit_status(
        self,
        state: CoreState,
        *,
        device_name: str | None = None,
        error_code: CoreFailureCode | None = None,
        retry_in_seconds: float | None = None,
        attempt: int | None = None,
    ) -> None:
        if self._status_sink is None:
            return
        self._status_sink(
            StatusEventMessage(
                type="status",
                generation=0,
                state=state,
                device_name=device_name,
                error_code=error_code,
                retry_in_seconds=retry_in_seconds,
                attempt=attempt,
            )
        )

    def _arm_shutdown_watchdog(self) -> None:
        with self._shutdown_watchdog_lock:
            if self._shutdown_watchdog is not None:
                return
            watchdog = threading.Timer(_SHUTDOWN_WATCHDOG_SECONDS, self._force_exit)
            watchdog.daemon = True
            self._shutdown_watchdog = watchdog
            watchdog.start()

    def _force_exit(self) -> None:
        with self._shutdown_watchdog_lock:
            self._shutdown_watchdog = None
        self._hard_exit(1)

    def _cancel_shutdown_watchdog(self) -> None:
        with self._shutdown_watchdog_lock:
            watchdog = self._shutdown_watchdog
            self._shutdown_watchdog = None
        if watchdog is not None:
            watchdog.cancel()

    async def install_signal_handlers(self) -> list[signal.Signals]:
        """Route SIGINT/SIGTERM (and SIGBREAK on Windows) to shutdown.

        The core installs these so a supervisor that cannot write the stop
        command can still stop it the classic way; the embedded runtime does
        not install any, matching its library role.
        """

        loop = asyncio.get_running_loop()
        installed_signals: list[signal.Signals] = []
        windows_break_signal = getattr(signal, "SIGBREAK", None)
        if os.name == "nt" and windows_break_signal is not None:
            try:
                signal.signal(
                    windows_break_signal,
                    lambda _signum, _frame: self.request_shutdown(),
                )
                installed_signals.append(windows_break_signal)
            except (OSError, ValueError):
                pass
        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(signum, self.request_shutdown)
            except (NotImplementedError, OSError):
                # Native Windows can use the console's KeyboardInterrupt; the
                # Unix source build gets an async wake-up for both signals.
                continue
            installed_signals.append(signum)
        return installed_signals

    def restore_signal_handlers(self, installed_signals: list[signal.Signals]) -> None:
        windows_break_signal = getattr(signal, "SIGBREAK", None)
        for signum in installed_signals:
            if windows_break_signal is not None and signum == windows_break_signal:
                with contextlib.suppress(OSError, ValueError):
                    signal.signal(signum, signal.SIG_DFL)
                continue
            with contextlib.suppress(NotImplementedError, OSError):
                asyncio.get_running_loop().remove_signal_handler(signum)

    async def run(self) -> int:
        attempt = 0
        try:
            while not self._stopping.is_set():
                retry_after: float | None = None
                retry_error: CoreFailureCode | None = None
                failure_detail: str | None = None
                self._online_established_at = None
                self._emit_status(CoreState.CONNECTING, attempt=attempt + 1)
                attempt_task = asyncio.create_task(self._run_connection_attempt())
                stop_task = asyncio.create_task(self._stopping.wait())
                done, _ = await asyncio.wait(
                    {attempt_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if stop_task in done:
                    attempt_task.cancel()
                    try:
                        await attempt_task
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        # The user stopped while an attempt was failing; the
                        # failure is moot and the stop result stands.
                        pass
                    return 0
                stop_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stop_task
                failed_attempt = False
                try:
                    disposition = attempt_task.result()
                except Exception as exc:
                    disposition = None
                    failed_attempt = True
                    disposition_from_error = reconnect_disposition_from_exception(exc)
                    retry_after = retry_after_from_exception(exc)
                    failure_detail = _connection_failure_diagnostics(
                        exc, self._config.token.reveal()
                    )
                    if disposition_from_error == ReconnectDisposition.PERMANENT_AUTH:
                        self._terminal_reason = "auth_rejected"
                        LOGGER.error(
                            "Device authentication was rejected (%s)", failure_detail
                        )
                        return 1
                    if disposition_from_error == ReconnectDisposition.PERMANENT_REPLACED:
                        self._terminal_reason = "connection_replaced"
                        LOGGER.error(
                            "This client was replaced by a newer device connection (%s)",
                            failure_detail,
                        )
                        return 1
                    if disposition_from_error == ReconnectDisposition.PERMANENT_CONFIG:
                        self._terminal_reason = "config_rejected"
                        detail = _sanitized_close_detail(exc)
                        if detail is not None:
                            detail = _redact_secret(detail, self._config.token.reveal())
                        suffix = f": {detail}" if detail else ""
                        LOGGER.error(
                            "Device server URL or protocol configuration was rejected%s (%s)",
                            suffix,
                            failure_detail,
                        )
                        return 78
                    if not self._ever_ready:
                        # The first connection failing is not a startup
                        # failure anymore; keep backing off until the user
                        # stops or the failure turns permanent.
                        retry_error = CoreFailureCode.SERVER_UNREACHABLE
                        LOGGER.warning(
                            "The initial device connection is unreachable; retrying (%s)",
                            failure_detail,
                        )
                if disposition == CloseDisposition.SHUTDOWN or self._stopping.is_set():
                    return 0
                if disposition == CloseDisposition.RETRY and failure_detail is None:
                    failure_detail = "remote_closed"
                online_stable = (
                    self._online_established_at is not None
                    and asyncio.get_running_loop().time() - self._online_established_at
                    >= _ONLINE_STABLE_SECONDS
                )
                if online_stable:
                    attempt = 0
                elif not failed_attempt:
                    retry_after = None
                    if not self._ever_ready:
                        retry_error = CoreFailureCode.SERVER_UNREACHABLE
                delay = reconnect_delay(
                    attempt,
                    retry_after=retry_after,
                    random_value=self._random_value(),
                )
                attempt += 1
                LOGGER.warning(
                    "Reconnecting in %.1fs (attempt %d, reason=%s)",
                    delay,
                    attempt,
                    failure_detail or "disconnected",
                )
                self._emit_status(
                    CoreState.RECONNECTING,
                    error_code=retry_error,
                    retry_in_seconds=delay,
                    attempt=attempt,
                )
                try:
                    await asyncio.wait_for(self._stopping.wait(), timeout=delay)
                except TimeoutError:
                    pass
            return 0
        finally:
            self._arm_shutdown_watchdog()
            await asyncio.gather(
                self._shutdown_exec_sessions(),
                self._shutdown_mcp(),
                self._shutdown_local_transfer_drains(),
            )
            if not self._shutdown_cleanup_incomplete:
                self._cancel_shutdown_watchdog()
            self._emit_status(CoreState.STOPPED)

    async def _run_connection_attempt(self) -> CloseDisposition:
        async with connect(
            self._config.websocket_url,
            additional_headers={"Authorization": f"Bearer {self._config.token.reveal()}"},
            compression=None,
            max_queue=1,
            max_size=12 * 1024 * 1024,
            ping_interval=None,
        ) as websocket:
            return await self.run_connection(websocket)

    async def run_connection(self, websocket: ClosableWebSocket) -> CloseDisposition:
        self._online_established_at = None
        self._config_generation += 1
        config_generation = self._config_generation
        writer = SerializedWriter()
        self._exec_writer = writer
        self._exec_writer_ready = False
        self._mcp_connections.result_sink = lambda result: writer.enqueue_critical(
            encode_frame(result)
        )
        writer_task = asyncio.create_task(writer.run(websocket))
        worker = _ToolWorker(self, writer)
        worker_failure_task = asyncio.create_task(_wait_for_worker_failure(worker.failed))
        directory_worker = _DirectoryControlWorker(self, writer)
        directory_worker_failure_task = asyncio.create_task(
            _wait_for_worker_failure(directory_worker.failed)
        )
        transfer_manager: TransferManager | None = None
        config_update_tasks: list[asyncio.Task[_PreparedConfig]] = []
        config_update_frames: dict[asyncio.Task[_PreparedConfig], ConfigUpdate] = {}
        pending_config_ack: ConfigUpdate | None = None
        config_ack_deadline: float | None = None
        config_bound_transfer_tasks: list[asyncio.Task[None]] = []
        validation_tasks: dict[asyncio.Task[ConfigValidateResult | None], UUID] = {}
        suppressed_validation_tasks: set[asyncio.Task[ConfigValidateResult | None]] = set()
        mcp_control_tasks: dict[asyncio.Task[None], UUID] = {}
        registration_signal_task: asyncio.Task[bool] | None = None
        registration_deadline: float | None = None
        mcp_attached = False
        receive_task: asyncio.Task[str | bytes | None] | None = None
        stopping_task = asyncio.create_task(self._stopping.wait())
        hello = self._hello_factory()
        acknowledged = False
        pending_hello_ack: HelloAck | None = None
        shutdown_requested = False
        hello_deadline = asyncio.get_running_loop().time() + _HELLO_ACK_TIMEOUT_SECONDS
        last_inbound_at = asyncio.get_running_loop().time()
        try:
            writer.enqueue_normal(encode_frame(hello))
            # The protocol requires hello to be the first outbound frame.
            hello_drain = asyncio.create_task(writer.drain())
            hello_wait: set[asyncio.Task[Any]] = {
                hello_drain,
                writer_task,
                stopping_task,
            }
            done, _ = await asyncio.wait(
                hello_wait,
                timeout=_HELLO_ACK_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stopping_task in done:
                shutdown_requested = True
                hello_drain.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hello_drain
                return CloseDisposition.SHUTDOWN
            if writer_task in done:
                writer_task.result()
            if hello_drain not in done:
                hello_drain.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hello_drain
                raise _RetryableProtocolError("Timed out sending hello")
            await hello_drain
            while True:
                if receive_task is None:
                    receive_task = asyncio.create_task(websocket.recv())
                wait_set: set[asyncio.Task[object]] = {
                    receive_task,
                    worker_failure_task,
                    directory_worker_failure_task,
                    writer_task,
                    stopping_task,
                }
                wait_set.update(config_update_tasks)
                wait_set.update(config_bound_transfer_tasks)
                wait_set.update(validation_tasks)
                wait_set.update(mcp_control_tasks)
                if (
                    acknowledged
                    and not self._mcp_supervisor.has_pending_registration
                    and registration_signal_task is None
                ):
                    registration_signal_task = asyncio.create_task(
                        self._mcp_supervisor.registration_changed.wait()
                    )
                if registration_signal_task is not None:
                    wait_set.add(registration_signal_task)
                timeout = None
                now = asyncio.get_running_loop().time()
                if not acknowledged:
                    timeout = max(0.0, hello_deadline - now)
                elif pending_config_ack is not None:
                    assert config_ack_deadline is not None
                    timeout = max(0.0, config_ack_deadline - now)
                if registration_deadline is not None:
                    registration_timeout = max(0.0, registration_deadline - now)
                    timeout = (
                        registration_timeout
                        if timeout is None
                        else min(timeout, registration_timeout)
                    )
                if acknowledged:
                    idle_remaining = max(
                        0.0,
                        last_inbound_at + self._inbound_idle_timeout_seconds - now,
                    )
                    timeout = idle_remaining if timeout is None else min(timeout, idle_remaining)
                done, _ = await asyncio.wait(
                    wait_set,
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    receive_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await receive_task
                    expired_at = asyncio.get_running_loop().time()
                    if pending_config_ack is not None and (
                        config_ack_deadline is None or expired_at >= config_ack_deadline
                    ):
                        raise _RetryableProtocolError(
                            "Timed out waiting for config applied acknowledgement"
                        )
                    if registration_deadline is not None and expired_at >= registration_deadline:
                        raise _RetryableProtocolError(
                            "Timed out waiting for MCP registration acknowledgement"
                        )
                    if not acknowledged:
                        raise _RetryableProtocolError("Timed out waiting for hello acknowledgement")
                    LOGGER.warning(
                        "Connection idle for %.1fs without any server frame; reconnecting",
                        self._inbound_idle_timeout_seconds,
                    )
                    raise _RetryableProtocolError(
                        "Connection went idle without server keepalive"
                    )
                if stopping_task in done:
                    shutdown_requested = True
                    receive_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await receive_task
                    return CloseDisposition.SHUTDOWN
                if writer_task in done:
                    writer_task.result()
                if worker_failure_task in done:
                    receive_task.cancel()
                    try:
                        await receive_task
                    except asyncio.CancelledError:
                        pass
                    worker_failure_task.result()
                if directory_worker_failure_task in done:
                    receive_task.cancel()
                    try:
                        await receive_task
                    except asyncio.CancelledError:
                        pass
                    directory_worker_failure_task.result()
                completed_controls = [task for task in mcp_control_tasks if task in done]
                for control_task in completed_controls:
                    control_task.result()
                    mcp_control_tasks.pop(control_task)
                completed_validations = [task for task in validation_tasks if task in done]
                for validation_task in completed_validations:
                    result = validation_task.result()
                    validation_tasks.pop(validation_task)
                    if result is not None and validation_task not in suppressed_validation_tasks:
                        writer.enqueue_normal(encode_frame(result))
                    suppressed_validation_tasks.discard(validation_task)
                if registration_signal_task is not None and registration_signal_task in done:
                    registration_signal_task.result()
                    registration_signal_task = None
                    self._mcp_supervisor.consume_registration_signal()
                    registration = self._mcp_supervisor.next_registration()
                    if registration is not None:
                        writer.enqueue_normal(encode_frame(registration))
                        registration_deadline = (
                            asyncio.get_running_loop().time() + _HELLO_ACK_TIMEOUT_SECONDS
                        )
                completed_updates = [task for task in config_update_tasks if task in done]
                completed_transfers = [task for task in config_bound_transfer_tasks if task in done]
                if completed_updates or completed_transfers:
                    for update_task in completed_updates:
                        update_task.result()
                        config_update_tasks.remove(update_task)
                        update = config_update_frames.pop(update_task)
                        if pending_config_ack is not None:
                            raise ProtocolError("Concurrent configuration updates are not allowed")
                        writer.enqueue_normal(
                            encode_frame(
                                ConfigApplied(
                                    id=update.id,
                                    config_revision=update.config_revision,
                                )
                            )
                        )
                        pending_config_ack = update
                        config_ack_deadline = (
                            asyncio.get_running_loop().time() + _HELLO_ACK_TIMEOUT_SECONDS
                        )
                    for transfer_task in completed_transfers:
                        transfer_task.result()
                        config_bound_transfer_tasks.remove(transfer_task)
                if receive_task not in done:
                    continue
                payload = receive_task.result()
                receive_task = None
                if payload is None:
                    return CloseDisposition.RETRY
                last_inbound_at = asyncio.get_running_loop().time()
                if isinstance(payload, bytes):
                    raise ProtocolError("Unexpected binary frame")
                frame = decode_server_frame(payload)
                if not acknowledged:
                    if pending_hello_ack is None:
                        if not isinstance(frame, HelloAck) or frame.id != hello.id:
                            raise ProtocolError("Expected matching hello acknowledgement")
                        await self._install_config(
                            frame.device_name,
                            frame.config,
                            generation=config_generation,
                        )
                        writer.enqueue_normal(
                            encode_frame(
                                ConfigApplied(
                                    id=frame.id,
                                    config_revision=frame.config_revision,
                                )
                            )
                        )
                        pending_hello_ack = frame
                        hello_deadline = (
                            asyncio.get_running_loop().time() + _HELLO_ACK_TIMEOUT_SECONDS
                        )
                        continue
                    if (
                        not isinstance(frame, ConfigAppliedAck)
                        or frame.id != pending_hello_ack.id
                        or frame.config_revision != pending_hello_ack.config_revision
                    ):
                        raise ProtocolError("Expected matching config applied acknowledgement")
                    assert self._active_config is not None
                    directory_manager = self._new_directory_manager(
                        Path(self._active_config.workspace_path),
                        self._active_config,
                        generation=config_generation,
                    )
                    self._directory_manager = directory_manager
                    transfer_manager = TransferManager(
                        TransferConfigSnapshot.from_values(
                            Path(self._active_config.workspace_path),
                            restrict_to_workspace=self._active_config.restrict_to_workspace,
                            ssrf_denylist=self._active_config.ssrf_denylist,
                            device_name=pending_hello_ack.device_name,
                        ),
                        server_url=self._config.server_url,
                        token=self._config.token.reveal(),
                        http_client=self._http_client,
                        path_locks=self._path_locks,
                        admission=self._local_transfer_admission,
                        drain_registry=self._local_transfer_drains,
                        directory_managers=lambda: cast(
                            tuple[DirectoryTransferHooks, ...],
                            self._directory_managers_for_generation(config_generation),
                        ),
                    )
                    self._transfer_manager = transfer_manager
                    self._config_revision = pending_hello_ack.config_revision
                    self._mcp_catalog = pending_hello_ack.mcp_catalog
                    for connection_result in await self._mcp_connections.reconcile(
                        pending_hello_ack.config.mcp_connections
                    ):
                        writer.enqueue_critical(encode_frame(connection_result))
                    await self._mcp_supervisor.activate_authoritative(
                        revision=pending_hello_ack.config_revision,
                        config=pending_hello_ack.config,
                        catalog=pending_hello_ack.mcp_catalog,
                    )
                    self._mcp_supervisor.attach_connection()
                    mcp_attached = True
                    acknowledged = True
                    self._ever_ready = True
                    # "Online" only after the matching hello/config-applied
                    # acknowledgement completed, with the Server device name.
                    self._online_established_at = asyncio.get_running_loop().time()
                    self._exec_writer_ready = True
                    self._flush_exec_exits()
                    LOGGER.info(
                        "Device connection online as %s", pending_hello_ack.device_name
                    )
                    self._emit_status(CoreState.ONLINE, device_name=pending_hello_ack.device_name)
                    continue
                if pending_config_ack is not None:
                    if isinstance(frame, RegisterMcpAck):
                        self._mcp_supervisor.accept_registration(frame)
                        registration_deadline = None
                        continue
                    if (
                        isinstance(frame, ConfigAppliedAck)
                        and frame.id == pending_config_ack.id
                        and frame.config_revision == pending_config_ack.config_revision
                    ):
                        self._config_revision = pending_config_ack.config_revision
                        self._mcp_catalog = pending_config_ack.mcp_catalog
                        for connection_result in await self._mcp_connections.reconcile(
                            pending_config_ack.config.mcp_connections
                        ):
                            writer.enqueue_critical(encode_frame(connection_result))
                        await self._mcp_supervisor.activate_authoritative(
                            revision=pending_config_ack.config_revision,
                            config=pending_config_ack.config,
                            catalog=pending_config_ack.mcp_catalog,
                            validation_id=pending_config_ack.id,
                        )
                        pending_config_ack = None
                        config_ack_deadline = None
                        continue
                    if isinstance(frame, Ping):
                        writer.enqueue_critical(encode_frame(Pong(id=frame.id)))
                        continue
                    if isinstance(frame, ErrorFrame):
                        continue
                    raise ProtocolError("Expected matching config applied acknowledgement")
                if isinstance(frame, Ping):
                    writer.enqueue_critical(encode_frame(Pong(id=frame.id)))
                elif isinstance(frame, McpConnectionAction):
                    task = self._mcp_connections.action(
                        frame, lambda result: writer.enqueue_critical(encode_frame(result))
                    )
                    mcp_control_tasks[task] = frame.id
                elif isinstance(frame, ConfigValidate):
                    validation_task = self._mcp_supervisor.begin_validation(frame)
                    validation_tasks[validation_task] = frame.id
                elif isinstance(frame, ConfigValidateCancel):
                    suppressed_validation_tasks.update(
                        task
                        for task, validation_id in validation_tasks.items()
                        if validation_id == frame.id
                    )
                    control_task = asyncio.create_task(
                        self._mcp_supervisor.cancel_validation(frame.id)
                    )
                    mcp_control_tasks[control_task] = frame.id
                elif isinstance(frame, RegisterMcpAck):
                    self._mcp_supervisor.accept_registration(frame)
                    registration_deadline = None
                elif isinstance(frame, ConfigUpdate):
                    if config_update_tasks or pending_config_ack is not None:
                        raise ProtocolError("Concurrent configuration updates are not allowed")
                    if (
                        self._config_revision is None
                        or frame.config_revision <= self._config_revision
                    ):
                        raise ProtocolError("Configuration revision is not newer")
                    update_task = self._schedule_config_update(
                        frame.device_name,
                        frame.config,
                        generation=config_generation,
                        previous=None,
                        transfer_manager=transfer_manager,
                    )
                    config_update_tasks.append(update_task)
                    config_update_frames[update_task] = frame
                elif isinstance(frame, ToolCall):
                    if self._tools is None:
                        raise ProtocolError("Tool call arrived before device configuration")
                    if config_update_tasks and frame.name in EXEC_TOOL_NAMES:
                        writer.enqueue_normal(encode_frame(self._busy_tool_result(frame)))
                        continue
                    if _is_directory_tool_call(frame):
                        manager = self._directory_manager_for_call(
                            frame,
                            generation=config_generation,
                            allow_new=not config_update_tasks,
                        )
                        if manager is None or not directory_worker.enqueue(frame, manager):
                            writer.enqueue_normal(encode_frame(self._busy_tool_result(frame)))
                        continue
                    dispatcher: ToolDispatcher = (
                        self._mcp_dispatcher if frame.mcp_route is not None else self._tools
                    )
                    if config_update_tasks and frame.mcp_route is None:
                        dispatcher = _ConfigBoundDispatcher(config_update_tasks[-1])
                    if not worker.enqueue(frame, dispatcher):
                        writer.enqueue_normal(encode_frame(self._busy_tool_result(frame)))
                elif isinstance(frame, ErrorFrame):
                    # Server errors are already correlated and safe to ignore here;
                    # untrusted details never become client logs.
                    continue
                elif isinstance(frame, TransferTicket) and config_update_tasks:
                    if transfer_manager is None:
                        raise ProtocolError("Transfer arrived before device configuration")
                    if len(config_bound_transfer_tasks) >= MAX_ACTIVE_TRANSFER_SLOTS:
                        transfer_manager.reject_busy_start(frame)
                    else:
                        config_bound_transfer_tasks.append(
                            self._schedule_config_bound_transfer(
                                transfer_manager,
                                frame,
                                prepared=config_update_tasks[-1],
                                previous=config_bound_transfer_tasks[-1]
                                if config_bound_transfer_tasks
                                else None,
                            )
                        )
                elif isinstance(frame, TransferTicket):
                    if transfer_manager is None:
                        raise ProtocolError("Transfer arrived before device configuration")
                    await transfer_manager.handle_ticket(frame)
                else:
                    raise ProtocolError("Unexpected server frame")
            return CloseDisposition.SHUTDOWN
        except _RetryableProtocolError:
            if not self._stopping.is_set():
                with contextlib.suppress(Exception):
                    await websocket.close(1001, "retry")
            raise
        except (ProtocolError, WriterOverflowError):
            if not self._stopping.is_set():
                try:
                    error = ErrorFrame(
                        code="protocol_invalid_frame", message="Invalid protocol frame"
                    )
                    writer.enqueue_critical(encode_frame(error))
                    await asyncio.wait_for(writer.drain(), _SHUTDOWN_GRACE_SECONDS)
                except (WriterOverflowError, TimeoutError):
                    pass
                await websocket.close(1002, "protocol_error")
                if not acknowledged:
                    # A peer that cannot complete the strict v3 handshake will
                    # not become compatible by reconnecting with the same
                    # binary/configuration.  Let run() classify this as a
                    # permanent protocol error (exit 78).
                    raise
                return CloseDisposition.RETRY
            shutdown_requested = True
            return CloseDisposition.SHUTDOWN
        finally:
            if mcp_attached:
                self._mcp_supervisor.detach_connection()
            if registration_signal_task is not None:
                registration_signal_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await registration_signal_task
            self._mcp_connections.result_sink = None
            for validation_task in validation_tasks:
                if not validation_task.done():
                    validation_task.cancel()
            for control_task in mcp_control_tasks:
                if not control_task.done():
                    control_task.cancel()
            if validation_tasks or mcp_control_tasks:
                await asyncio.gather(
                    *validation_tasks,
                    *mcp_control_tasks,
                    return_exceptions=True,
                )
            for config_update_task in config_update_tasks:
                if not config_update_task.done():
                    config_update_task.cancel()
            for transfer_task in config_bound_transfer_tasks:
                if not transfer_task.done():
                    transfer_task.cancel()
            if config_bound_transfer_tasks:
                await asyncio.gather(*config_bound_transfer_tasks, return_exceptions=True)
            if self._config_generation == config_generation:
                self._config_generation += 1
            shutdown_requested = shutdown_requested or self._stopping.is_set()
            stopping_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stopping_task
            if receive_task is not None:
                receive_task.cancel()
                try:
                    await receive_task
                except asyncio.CancelledError:
                    pass
            worker_failure_task.cancel()
            with contextlib.suppress(BaseException):
                await worker_failure_task
            directory_worker_failure_task.cancel()
            with contextlib.suppress(BaseException):
                await directory_worker_failure_task
            await directory_worker.stop()
            transfer_shutdown_task: asyncio.Task[None] | None = None
            if transfer_manager is not None:
                transfer_shutdown_task = asyncio.create_task(
                    transfer_manager.shutdown(
                        code="tool_device_unreachable"
                        if shutdown_requested
                        else "peer_disconnected"
                    )
                )
            self._transfer_manager = None
            if transfer_shutdown_task is not None:
                # Let shutdown enqueue terminal transfer frames before the
                # writer begins its own stop sequence.
                await asyncio.sleep(0)
            if self._exec_writer is writer:
                self._exec_writer_ready = False
                self._exec_writer = None
            await _stop_writer(writer, writer_task)
            transfer_stopped = True
            if transfer_shutdown_task is not None:
                done, _ = await asyncio.wait(
                    {transfer_shutdown_task}, timeout=_SHUTDOWN_GRACE_SECONDS
                )
                transfer_stopped = transfer_shutdown_task in done
                if transfer_stopped:
                    _consume_task_result(transfer_shutdown_task)
                else:
                    assert transfer_manager is not None
                    self._local_transfer_drains.retain(
                        transfer_shutdown_task, owner=transfer_manager
                    )
            await self._retire_directory_generation(config_generation)
            worker_stopped = await worker.stop(
                timeout=_SHUTDOWN_GRACE_SECONDS if shutdown_requested else None
            )
            config_stopped = await self._wait_for_config_tasks(
                timeout=_SHUTDOWN_GRACE_SECONDS if shutdown_requested else None
            )
            if shutdown_requested and (not worker_stopped or not config_stopped):
                self._shutdown_cleanup_incomplete = True
            if shutdown_requested:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(writer.drain(), _SHUTDOWN_GRACE_SECONDS)
            if shutdown_requested:
                with contextlib.suppress(Exception):
                    await websocket.close(1001, "shutdown")
            if not self._shutdown_cleanup_incomplete:
                self._cancel_shutdown_watchdog()

    def _default_dispatcher(
        self, workspace: Path, restrict_to_workspace: bool, denylist: list[str]
    ) -> LocalToolDispatcher:
        return ClientToolDispatcher(
            workspace,
            restrict_to_workspace=restrict_to_workspace,
            ssrf_denylist=denylist,
            path_locks=self._path_locks,
            transfer_admission=self._local_transfer_admission,
            transfer_drains=self._local_transfer_drains,
        )

    def _new_directory_manager(
        self, workspace: Path, config: DeviceConfig, *, generation: int
    ) -> DirectoryJobManager:
        return DirectoryJobManager(
            workspace,
            restrict_to_workspace=config.restrict_to_workspace,
            path_locks=self._path_locks,
            admission=self._local_transfer_admission,
            idle_timeout_seconds=TRANSFER_IDLE_TIMEOUT_SECONDS,
            queue_timeout_seconds=TRANSFER_IDLE_TIMEOUT_SECONDS,
            generation=generation,
            lifecycle_credits=self._directory_lifecycle_credits,
        )

    def _directory_managers_for_generation(
        self, generation: int
    ) -> tuple[DirectoryJobManager, ...]:
        values: list[DirectoryJobManager] = []
        current = self._directory_manager
        if current is not None and current.generation == generation:
            values.append(current)
        values.extend(
            manager
            for manager in self._retired_directory_managers
            if manager.generation == generation and manager is not current
        )
        return tuple(values)

    def _directory_manager_for_call(
        self, call: ToolCall, *, generation: int, allow_new: bool
    ) -> DirectoryJobManager | None:
        managers = self._directory_managers_for_generation(generation)
        current = self._directory_manager
        operation = call.args.get("operation")
        operation_id_value = call.args.get("directory_operation_id")
        if isinstance(operation_id_value, str):
            with contextlib.suppress(ValueError):
                operation_id = UUID(operation_id_value)
                role: Literal["source", "destination"] = (
                    "source" if operation in _SOURCE_DIRECTORY_OPERATIONS else "destination"
                )
                owners = [
                    manager for manager in managers if manager.owns_operation(operation_id, role)
                ]
                if len(owners) > 1:
                    raise ProtocolError("Directory operation ownership is ambiguous")
                if owners:
                    return owners[0]
        if allow_new and current is not None and current.generation == generation:
            return current
        return None

    async def _retire_directory_manager(
        self,
        manager: DirectoryJobManager,
        *,
        preserve_finalized: bool,
        drop_when_drained: bool,
    ) -> None:
        if self._directory_manager is manager:
            self._directory_manager = None
        self._retired_directory_managers.add(manager)
        previous_retirement = self._directory_retirement_tasks.pop(manager, None)
        if previous_retirement is not None:
            previous_retirement.cancel()
            await asyncio.gather(previous_retirement, return_exceptions=True)
        quiescent = await manager.aclose(
            grace_seconds=0.1,
            preserve_finalized=preserve_finalized,
            final=drop_when_drained,
        )
        if drop_when_drained and quiescent:
            manager.discard_lifecycle()
            self._retired_directory_managers.discard(manager)
            return
        if not quiescent and not drop_when_drained:
            drain = asyncio.create_task(manager.wait_for_drain(timeout_seconds=None))
            self._local_transfer_drains.retain(drain, owner=manager)

        async def finish_retirement() -> None:
            if drop_when_drained:
                if not quiescent:
                    await manager.wait_for_drain(timeout_seconds=None)
                manager.discard_lifecycle()
            else:
                await manager.wait_for_lifecycle_empty(timeout_seconds=None)
                await manager.aclose(
                    grace_seconds=0,
                    preserve_finalized=True,
                    final=True,
                )
            self._retired_directory_managers.discard(manager)

        task = asyncio.create_task(finish_retirement())
        self._directory_retirement_tasks[manager] = task
        if drop_when_drained:
            self._local_transfer_drains.retain(task, owner=manager)

        def retired(completed: asyncio.Task[None]) -> None:
            if self._directory_retirement_tasks.get(manager) is completed:
                self._directory_retirement_tasks.pop(manager, None)
            _consume_task_result(completed)

        task.add_done_callback(retired)

    async def _retire_directory_generation(self, generation: int) -> None:
        for manager in self._directory_managers_for_generation(generation):
            await self._retire_directory_manager(
                manager,
                preserve_finalized=False,
                drop_when_drained=True,
            )

    def _new_hello(self) -> Hello:
        system = platform.system().lower()
        if system == "darwin":
            operating_system = "darwin"
        elif system == "windows":
            operating_system = "windows"
        else:
            operating_system = "linux"
        return Hello.new(
            client_version=__version__,
            operating_system=cast(Literal["linux", "darwin", "windows"], operating_system),
            shells=ShellMetadata(
                default=self._shell_inventory.default,
                available=list(self._shell_inventory.available),
            ),
        )

    async def _install_config(
        self,
        device_name: str,
        config: DeviceConfig,
        *,
        generation: int | None = None,
    ) -> ToolDispatcher:
        expected_generation = generation
        task = asyncio.create_task(
            asyncio.to_thread(
                _prepare_config_candidate,
                self._tool_dispatcher_factory,
                device_name,
                config,
            )
        )
        self._track_config_task(task)
        try:
            candidate = await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise _RetryableConfigError(
                "Device workspace configuration could not be prepared"
            ) from None
        if expected_generation is not None and expected_generation != self._config_generation:
            raise asyncio.CancelledError
        prepared = await self._bind_exec_policy(
            candidate,
            expected_generation=expected_generation,
        )
        return self._activate_prepared_config(prepared).dispatcher

    def _schedule_config_update(
        self,
        device_name: str,
        config: DeviceConfig,
        *,
        generation: int,
        previous: asyncio.Task[_PreparedConfig] | None,
        transfer_manager: TransferManager | None,
    ) -> asyncio.Task[_PreparedConfig]:
        async def install() -> _PreparedConfig:
            if previous is not None:
                await asyncio.shield(previous)
            prepare_task = asyncio.create_task(
                asyncio.to_thread(
                    _prepare_config_candidate,
                    self._tool_dispatcher_factory,
                    device_name,
                    config,
                )
            )
            self._track_config_task(prepare_task)
            try:
                candidate = await asyncio.shield(prepare_task)
            except asyncio.CancelledError:
                raise
            except Exception:
                raise _RetryableConfigError(
                    "Device workspace configuration could not be prepared"
                ) from None
            if generation != self._config_generation:
                raise asyncio.CancelledError
            prepared = await self._bind_exec_policy(
                candidate,
                expected_generation=generation,
            )
            self._activate_prepared_config(prepared)
            previous_directory_manager = self._directory_manager
            replacement_directory_manager = self._new_directory_manager(
                prepared.workspace,
                prepared.config,
                generation=generation,
            )
            self._directory_manager = replacement_directory_manager
            if previous_directory_manager is not None:
                await self._retire_directory_manager(
                    previous_directory_manager,
                    preserve_finalized=True,
                    drop_when_drained=False,
                )
            if transfer_manager is not None:
                transfer_manager.update_config(_transfer_snapshot(prepared))
            return prepared

        task = asyncio.create_task(install())
        self._track_config_task(task)
        return task

    @staticmethod
    def _schedule_config_bound_transfer(
        transfer_manager: TransferManager,
        frame: TransferTicket,
        *,
        prepared: asyncio.Task[_PreparedConfig],
        previous: asyncio.Task[None] | None,
    ) -> asyncio.Task[None]:
        async def dispatch() -> None:
            if previous is not None:
                await asyncio.shield(previous)
            installed = await asyncio.shield(prepared)
            await transfer_manager.handle_ticket(
                frame,
                start_snapshot=_transfer_snapshot(installed),
            )

        return asyncio.create_task(dispatch())

    def _activate_prepared_config(self, prepared: _PreparedConfig) -> _PreparedConfig:
        self._active_config = prepared.config.model_copy(
            update={"workspace_path": str(prepared.workspace)}
        )
        self._device_name = prepared.device_name
        self._tools = prepared.dispatcher
        return prepared

    async def _bind_exec_policy(
        self,
        candidate: _PreparedConfigCandidate,
        *,
        expected_generation: int | None,
    ) -> _PreparedConfig:
        key = (
            candidate.workspace,
            candidate.config.restrict_to_workspace,
            candidate.config.shell_timeout_max,
            tuple(candidate.config.env_allowlist),
            self._shell_inventory.available,
            self._shell_inventory.default,
        )
        async with self._exec_policy_lock:
            if expected_generation is not None and expected_generation != self._config_generation:
                raise asyncio.CancelledError
            if key != self._exec_policy_key:
                self._exec_policy_epoch += 1
                policy = ExecPolicy(
                    workspace=candidate.workspace,
                    restrict_to_workspace=candidate.config.restrict_to_workspace,
                    shell_timeout_max=candidate.config.shell_timeout_max,
                    env_allowlist=tuple(candidate.config.env_allowlist),
                    available_shells=self._shell_inventory.available,
                    default_shell=self._shell_inventory.default,
                    epoch=self._exec_policy_epoch,
                )
                apply_task = asyncio.create_task(self._exec_sessions.apply_policy(policy))
                cancelled = False
                try:
                    while True:
                        try:
                            await asyncio.shield(apply_task)
                            break
                        except asyncio.CancelledError:
                            cancelled = True
                            if apply_task.done():
                                apply_task.result()
                except RuntimeError:
                    if cancelled:
                        raise asyncio.CancelledError
                    raise _RetryableConfigError(
                        "Exec policy cleanup could not be completed"
                    ) from None
                self._exec_policy_key = key
                self._exec_policy = policy
                if cancelled:
                    raise asyncio.CancelledError
            else:
                assert self._exec_policy is not None
                policy = self._exec_policy
        return _PreparedConfig(
            workspace=candidate.workspace,
            dispatcher=_DeviceToolDispatcher(
                candidate.dispatcher,
                ExecToolDispatcher(self._exec_sessions, policy),
                allow_exec=candidate.config.allow_exec,
                allow_file_write=candidate.config.allow_file_write,
                allow_web_fetch=candidate.config.allow_web_fetch,
            ),
            config=candidate.config,
            device_name=candidate.device_name,
        )

    async def _shutdown_exec_sessions(self) -> None:
        if self._exec_shutdown:
            return
        self._exec_shutdown = True
        self._arm_shutdown_watchdog()
        task = asyncio.create_task(self._exec_sessions.shutdown())
        try:
            complete = await asyncio.wait_for(asyncio.shield(task), _SHUTDOWN_WATCHDOG_SECONDS)
            if not complete:
                self._shutdown_cleanup_incomplete = True
        except TimeoutError:
            self._shutdown_cleanup_incomplete = True
            task.cancel()
            task.add_done_callback(_consume_task_result)
        except Exception:
            self._shutdown_cleanup_incomplete = True

    async def _shutdown_mcp(self) -> None:
        if self._mcp_shutdown:
            return
        self._mcp_shutdown = True
        pending = [task for task in self._mcp_invocation_tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            await self._mcp_connections.shutdown()
            await self._mcp_supervisor.shutdown()
        except Exception:
            self._shutdown_cleanup_incomplete = True

    async def _shutdown_local_transfer_drains(self) -> None:
        try:
            complete = await self._local_transfer_drains.wait(
                timeout_seconds=_SHUTDOWN_WATCHDOG_SECONDS
            )
        except Exception:
            self._shutdown_cleanup_incomplete = True
            return
        if not complete:
            self._shutdown_cleanup_incomplete = True

    def _track_config_task(self, task: asyncio.Task[Any]) -> None:
        self._config_tasks.add(task)
        task.add_done_callback(self._config_task_done)

    def _config_task_done(self, task: asyncio.Task[Any]) -> None:
        self._config_tasks.discard(task)
        if not task.cancelled():
            with contextlib.suppress(BaseException):
                task.exception()

    async def _wait_for_config_tasks(self, *, timeout: float | None) -> bool:
        pending = {task for task in self._config_tasks if not task.done()}
        if not pending:
            return True
        if timeout is None:
            await asyncio.wait(pending)
            return True
        _, remaining = await asyncio.wait(pending, timeout=timeout)
        return not remaining

    async def _run_tool(
        self, call: ToolCall, dispatcher: _QueuedToolDispatcher | None = None
    ) -> ToolResult:
        active_dispatcher = dispatcher or self._tools
        if active_dispatcher is None:
            raise ProtocolError("Tool call arrived before device configuration")
        execute_call = getattr(active_dispatcher, "execute_call", None)
        if callable(execute_call):
            output = await execute_call(call)
        else:
            execute = getattr(active_dispatcher, "execute", None)
            if not callable(execute):
                raise ProtocolError("Tool dispatcher is unavailable")
            output = await execute(call.name, call.args)
        return self._result_with_credit(call, output)

    async def _run_directory_tool(self, call: ToolCall, manager: DirectoryJobManager) -> ToolResult:
        try:
            result = await manager.handle(call.args)
            output = ToolOutput(result.model_dump_json())
        except ToolFailure as exc:
            output = ToolOutput(
                content=f"[{exc.code}] {exc.message}",
                is_error=True,
                code=exc.code,
            )
        except ValidationError:
            output = ToolOutput(
                content="[tool_invalid_args] Directory action arguments are invalid",
                is_error=True,
                code="tool_invalid_args",
            )
        except OSError as exc:
            code = (
                "workspace_permission_denied"
                if exc.errno in {getattr(os, "EACCES", 13), getattr(os, "EPERM", 1)}
                else "workspace_storage_unavailable"
            )
            output = ToolOutput(
                content=f"[{code}] Directory filesystem operation failed",
                is_error=True,
                code=code,
            )
        return self._result_with_credit(call, output)

    def _start_mcp_tool(
        self,
        call: ToolCall,
        invocation: McpInvocationLease,
    ) -> asyncio.Task[ToolResult]:
        task = asyncio.create_task(
            self._run_reserved_mcp_tool(call, invocation),
            name=f"mcp-tool-{call.id}",
        )
        self._mcp_invocation_tasks.add(task)
        task.add_done_callback(lambda completed: self._mcp_tool_done(completed, invocation))
        return task

    def _mcp_tool_done(
        self,
        task: asyncio.Task[ToolResult],
        invocation: McpInvocationLease,
    ) -> None:
        invocation.release()
        self._mcp_invocation_tasks.discard(task)
        if not task.cancelled():
            with contextlib.suppress(BaseException):
                task.exception()

    async def _run_reserved_mcp_tool(
        self,
        call: ToolCall,
        invocation: McpInvocationLease,
    ) -> ToolResult:
        return self._result_with_credit(call, await invocation.invoke())

    @staticmethod
    def _result_with_credit(call: ToolCall, output: ToolOutput) -> ToolResult:
        result = ToolResult(
            id=call.id,
            content=cast(Any, output.content),
            is_error=output.is_error,
            code=output.code,
        )
        if len(encode_frame(result).encode("utf-8")) <= call.max_result_bytes:
            return result
        reduced = ToolResult(
            id=call.id,
            content="[tool_result_too_large] Tool result exceeded its response credit",
            is_error=True,
            code="tool_result_too_large",
        )
        if len(encode_frame(reduced).encode("utf-8")) > call.max_result_bytes:
            raise ProtocolError("Tool result credit cannot carry an error result")
        return reduced

    @staticmethod
    def _busy_tool_result(call: ToolCall) -> ToolResult:
        return ClientRuntime._result_with_credit(
            call,
            ToolOutput(
                content="[tool_device_busy] Device tool queue is full; try again",
                is_error=True,
                code="tool_device_busy",
            ),
        )


def _prepare_workspace(value: str) -> Path:
    if "\x00" in value:
        raise ProtocolError("Workspace path is invalid")
    if value == "~":
        workspace = Path.home()
    elif value.startswith("~/") or value.startswith("~\\"):
        workspace = Path.home() / value[2:]
    else:
        workspace = Path(value)
    try:
        if workspace.exists() or workspace.is_symlink():
            mode = os.lstat(workspace).st_mode
            attributes = getattr(os.lstat(workspace), "st_file_attributes", 0)
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            if stat.S_ISLNK(mode) or attributes & reparse_flag:
                raise ProtocolError("Workspace path is unavailable")
        workspace.mkdir(parents=True, exist_ok=True)
        if not workspace.is_dir():
            raise ProtocolError("Workspace path is unavailable")
    except OSError as exc:
        raise ProtocolError("Workspace path is unavailable") from exc
    return workspace


def _prepare_config_candidate(
    factory: Callable[[Path, bool, list[str]], LocalToolDispatcher],
    device_name: str,
    config: DeviceConfig,
) -> _PreparedConfigCandidate:
    workspace = _prepare_workspace(config.workspace_path)
    dispatcher = factory(
        workspace,
        config.restrict_to_workspace,
        config.ssrf_denylist,
    )
    return _PreparedConfigCandidate(
        workspace=workspace,
        dispatcher=dispatcher,
        config=config,
        device_name=device_name,
    )


def _transfer_snapshot(prepared: _PreparedConfig) -> TransferConfigSnapshot:
    return TransferConfigSnapshot.from_values(
        prepared.workspace,
        restrict_to_workspace=prepared.config.restrict_to_workspace,
        ssrf_denylist=prepared.config.ssrf_denylist,
        device_name=prepared.device_name,
    )


async def _wait_for_worker_failure(failure: asyncio.Future[None]) -> str | bytes | None:
    await failure
    raise AssertionError("Tool worker finished without a failure")


def _dispatcher_has_pending_blocking(dispatcher: object) -> bool:
    checker = getattr(dispatcher, "has_pending_blocking", None)
    return bool(checker()) if callable(checker) else False


async def _wait_for_dispatcher_blocking(dispatcher: object) -> None:
    waiter = getattr(dispatcher, "wait_for_pending_blocking", None)
    if callable(waiter):
        await waiter()


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    with contextlib.suppress(BaseException):
        task.exception()


async def _wait_task_bounded(task: asyncio.Task[Any], timeout: float) -> bool:
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if task in done:
        _consume_task_result(task)
        return True
    task.add_done_callback(_consume_task_result)
    task.cancel()
    return False


async def _stop_writer(writer: SerializedWriter, writer_task: asyncio.Task[None]) -> None:
    """Bound shutdown even when the socket's send call never returns."""

    stop_task = asyncio.create_task(writer.stop())
    try:
        await asyncio.wait_for(asyncio.shield(stop_task), _SHUTDOWN_GRACE_SECONDS)
    except TimeoutError:
        stop_task.cancel()
    writer_task.cancel()
    pending = {task for task in (stop_task, writer_task) if not task.done()}
    if pending:
        done, pending = await asyncio.wait(pending, timeout=_SHUTDOWN_GRACE_SECONDS)
        for task in done:
            _consume_task_result(task)
        for task in pending:
            task.add_done_callback(_consume_task_result)
            task.cancel()


def _extract_http_status(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if not isinstance(status, int):
        status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) else None


def _extract_close_code(exc: BaseException) -> int | None:
    close_code = getattr(exc, "code", None)
    if not isinstance(close_code, int):
        for attribute in ("rcvd", "sent"):
            close_code = getattr(getattr(exc, attribute, None), "code", None)
            if isinstance(close_code, int):
                break
    return close_code if isinstance(close_code, int) else None


def _redact_secret(text: str, secret: str) -> str:
    return text.replace(secret, "<redacted>") if secret else text


def _connection_failure_diagnostics(exc: BaseException, secret: str) -> str:
    parts = [f"exc_type={type(exc).__name__}"]
    status = _extract_http_status(exc)
    if status is not None:
        parts.append(f"http_status={status}")
    close_code = _extract_close_code(exc)
    if close_code is not None:
        parts.append(f"close_code={close_code}")
    detail = _sanitized_close_detail(exc)
    if detail is not None:
        detail = _redact_secret(detail, secret)
        if detail:
            parts.append(f"detail={detail}")
    return " ".join(parts)


def reconnect_disposition(
    *, http_status: int | None = None, close_code: int | None = None
) -> ReconnectDisposition:
    if http_status is not None:
        if http_status in {401, 403}:
            return ReconnectDisposition.PERMANENT_AUTH
        if http_status in {400, 404, 405, 410, 426}:
            return ReconnectDisposition.PERMANENT_CONFIG
        return ReconnectDisposition.RETRY
    if close_code is not None:
        if close_code == 4401:
            return ReconnectDisposition.PERMANENT_AUTH
        if close_code == 4000:
            return ReconnectDisposition.PERMANENT_REPLACED
        if close_code == 4409:
            return ReconnectDisposition.PERMANENT_CONFIG
        return ReconnectDisposition.RETRY
    return ReconnectDisposition.RETRY


def reconnect_disposition_from_exception(exc: BaseException) -> ReconnectDisposition:
    status = _extract_http_status(exc)
    close_code = _extract_close_code(exc)
    if status is not None or close_code is not None:
        return reconnect_disposition(http_status=status, close_code=close_code)
    if isinstance(
        exc,
        (
            OSError,
            TimeoutError,
            EOFError,
            _RetryableConfigError,
            _RetryableProtocolError,
            WebSocketException,
        ),
    ):
        return ReconnectDisposition.RETRY
    return ReconnectDisposition.PERMANENT_CONFIG


def retry_after_from_exception(exc: BaseException, *, now: datetime | None = None) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    value = headers.get("Retry-After")
    if not isinstance(value, str):
        return None
    try:
        return min(30.0, max(0.0, float(value)))
    except ValueError:
        try:
            deadline = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        current = now or datetime.now(UTC)
        return min(30.0, max(0.0, (deadline - current).total_seconds()))


def _sanitized_close_detail(exc: BaseException) -> str | None:
    """Return a bounded, control-free 4409 detail without echoing raw bodies."""

    reason: object | None = getattr(exc, "reason", None)
    if reason is None:
        for attribute in ("rcvd", "sent"):
            close = getattr(exc, attribute, None)
            reason = getattr(close, "reason", None)
            if reason is not None:
                break
    if not isinstance(reason, str):
        return None
    cleaned = "".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in reason)
    cleaned = " ".join(cleaned.split())
    return cleaned[:256] or None


def reconnect_delay(
    attempt: int, *, retry_after: float | None = None, random_value: float
) -> float:
    if retry_after is not None:
        return min(30.0, max(0.0, retry_after))
    base = min(30.0, float(2 ** min(max(attempt, 0), 5)))
    jitter = 0.8 + (0.4 * min(1.0, max(0.0, random_value)))
    return base * jitter
