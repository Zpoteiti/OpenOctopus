"""M5-PR3: zero-host cloud Python sandbox on ``pydantic-monty``.

Iron-clad constraints for the 1.7Gi VPS:

- **Zero host exposure**: no host directory mounts, no ``os.environ``, no
  ``/etc/*``, ``/proc/*``, ``/opt/openoctopus/.env``, no ``subprocess``, no
  raw ``socket``, no ``ctypes``. The Monty OSPolicy is fully closed, so any
  host-state call is refused inside the sandbox.
- **Per-invoker workspace access only**: the sandbox imports a controlled
  ``oo_workspace`` module whose ``workspace_read`` / ``workspace_write``
  callbacks resolve through the existing ``WorkspaceService`` (S3-backed,
  tenant-isolated, path-validated) for the invoking user only.
- **Hard resource limits**: 64 MiB memory, 10s feed/turn duration, bounded
  recursion depth and suspension count, and truncated captured output.
- **Process-level concurrency**: global concurrency 4, per-user concurrency 1,
  queue timeout 10s.

Monty execution is synchronous (Rust workers), so it runs in a worker thread
and host callbacks bridge back to the event loop via
``run_coroutine_threadsafe``.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import monotonic
from typing import Any
from uuid import UUID

from pydantic_monty import (
    ExternalException,
    ExternalModule,
    ExternalReturnValue,
    FunctionSnapshot,
    Monty,
    MontyComplete,
    MontyError,
    ResourceLimits,
)
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.errors.codes import ErrorCode
from openctopus_server.services.system_config import load_cloud_sandbox_enabled
from openctopus_server.tools.base import Tool, ToolContext, ToolResult, ToolRoutingMode
from openctopus_server.tools.result import normalize_tool_result
from openctopus_server.workspace.service import WorkspaceService

_LOGGER = logging.getLogger(__name__)

SANDBOX_MEMORY_BYTES = 64 * 1024 * 1024
SANDBOX_TIMEOUT_SECONDS = 10.0
SANDBOX_MAX_RECURSION_DEPTH = 200
SANDBOX_MAX_SUSPENSIONS = 100
SANDBOX_GLOBAL_CONCURRENCY = 4
SANDBOX_USER_CONCURRENCY = 1
SANDBOX_QUEUE_TIMEOUT_SECONDS = 10.0
SANDBOX_OUTPUT_MAX_CHARS = 50_000
SANDBOX_CALLBACK_TIMEOUT_SECONDS = 30.0

SANDBOX_TOOL_NAME = "run_python_sandbox"
_SANDBOX_MODULE_NAME = "oo_workspace"


class SandboxBusyError(Exception):
    """The sandbox concurrency admission queue timed out."""


@dataclass(frozen=True, slots=True)
class SandboxResult:
    output: str
    is_error: bool
    code: ErrorCode | None = None
    duration_ms: int = 0


_pool: Monty | None = None
_pool_thread_lock = threading.Lock()
_global_slots: asyncio.Semaphore | None = None
_user_slots: dict[UUID, asyncio.Semaphore] = {}


def _resource_limits() -> ResourceLimits:
    return {
        "max_feed_duration_secs": SANDBOX_TIMEOUT_SECONDS,
        "max_turn_duration_secs": SANDBOX_TIMEOUT_SECONDS,
        "max_memory": SANDBOX_MEMORY_BYTES,
        "max_recursion_depth": SANDBOX_MAX_RECURSION_DEPTH,
        "max_suspensions": SANDBOX_MAX_SUSPENSIONS,
        "max_total_sleep_secs": SANDBOX_TIMEOUT_SECONDS,
    }


def _get_pool() -> Monty:
    """Lazily create the shared Monty worker pool (never torn down)."""

    global _pool
    with _pool_thread_lock:
        if _pool is None:
            _pool = Monty(min_processes=1, max_processes=2)
            _pool.__enter__()
        return _pool


@asynccontextmanager
async def _admission(user_id: UUID) -> AsyncIterator[None]:
    """Bound global and per-user concurrency with a queue timeout."""

    global _global_slots
    if _global_slots is None:
        _global_slots = asyncio.Semaphore(SANDBOX_GLOBAL_CONCURRENCY)
    user_slots = _user_slots.setdefault(
        user_id, asyncio.Semaphore(SANDBOX_USER_CONCURRENCY)
    )
    user_acquired = False
    global_acquired = False
    try:
        try:
            await asyncio.wait_for(user_slots.acquire(), timeout=SANDBOX_QUEUE_TIMEOUT_SECONDS)
            user_acquired = True
            await asyncio.wait_for(_global_slots.acquire(), timeout=SANDBOX_QUEUE_TIMEOUT_SECONDS)
            global_acquired = True
        except TimeoutError:
            raise SandboxBusyError("Sandbox capacity is exhausted; retry shortly") from None
        yield
    finally:
        if global_acquired:
            _global_slots.release()
        if user_acquired:
            user_slots.release()


def _run_blocking(
    *,
    code: str,
    user_id: UUID,
    workspace_service: WorkspaceService,
    engine: AsyncEngine,
    loop: asyncio.AbstractEventLoop,
) -> SandboxResult:
    started = monotonic()
    captured: list[str] = []

    def _capture(stream: Any, text: Any) -> None:
        body = text if isinstance(text, str) else str(text)
        if len("".join(captured)) < SANDBOX_OUTPUT_MAX_CHARS:
            captured.append(body if stream == "stdout" else f"[stderr] {body}")

    def _bridge(callback_name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        future = asyncio.run_coroutine_threadsafe(
            _dispatch_callback(
                callback_name,
                args,
                kwargs,
                user_id=user_id,
                workspace_service=workspace_service,
                engine=engine,
            ),
            loop,
        )
        return future.result(timeout=SANDBOX_CALLBACK_TIMEOUT_SECONDS)

    module = ExternalModule(
        attrs={
            "workspace_read": lambda path: _bridge("workspace_read", (path,), {}),
            "workspace_write": lambda path, content: _bridge(
                "workspace_write", (path, content), {}
            ),
        }
    )

    with _get_pool().checkout(
        limits=_resource_limits(),
        os_policy={},
        external_modules={_SANDBOX_MODULE_NAME: module},
    ) as session:
        state = session.feed_start(code, print_callback=_capture)
        steps = 0
        while not isinstance(state, MontyComplete):
            steps += 1
            if steps > 10_000:
                raise MontyError("Sandbox exceeded the maximum snapshot step count")
            if isinstance(state, FunctionSnapshot):
                if state.is_os_function:
                    # Fully closed OSPolicy: host-state calls are refused in-sandbox.
                    state = state.resume_auto()
                    continue
                function_name = state.function_name
                suffix = function_name.split(".", 1)[1] if "." in function_name else function_name
                if suffix not in {"workspace_read", "workspace_write"}:
                    state = state.resume(
                        ExternalException(
                            exception=NameError(f"Unknown sandbox function: {function_name}")
                        )
                    )
                    continue
                call_state = state
                try:
                    result = _bridge(suffix, tuple(call_state.args), dict(call_state.kwargs))
                    state = call_state.resume(ExternalReturnValue(return_value=result))
                except Exception as exc:
                    # Deliver the host-side failure into the sandbox so its own
                    # try/except can react; the run itself stays alive.
                    state = call_state.resume(ExternalException(exception=exc))
            else:
                # Name lookup or unresolved future: let Monty apply its default
                # (an undefined name raises NameError inside the sandbox).
                state = state.resume_auto()

    output = "".join(captured)
    if len(output) > SANDBOX_OUTPUT_MAX_CHARS:
        output = output[:SANDBOX_OUTPUT_MAX_CHARS] + "\n... (truncated)"
    return SandboxResult(
        output=output,
        is_error=False,
        duration_ms=max(0, int((monotonic() - started) * 1000)),
    )


async def _dispatch_callback(
    callback_name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    user_id: UUID,
    workspace_service: WorkspaceService,
    engine: AsyncEngine,
) -> Any:
    """Resolve one sandbox host callback through the invoking user's Workspace."""

    if callback_name == "workspace_read":
        path = args[0] if args else kwargs.get("path", "")
        if not isinstance(path, str):
            raise TypeError("workspace_read expects a string path")
        async with AsyncSession(engine, expire_on_commit=False) as db:
            data = await workspace_service.read(db, user_id=user_id, path=path)
        return data.decode("utf-8", errors="replace")
    if callback_name == "workspace_write":
        path = args[0] if args else kwargs.get("path", "")
        content = args[1] if len(args) > 1 else kwargs.get("content", "")
        if not isinstance(path, str) or not isinstance(content, str):
            raise TypeError("workspace_write expects a string path and content")
        async with AsyncSession(engine, expire_on_commit=False) as db:
            await workspace_service.write(db, user_id=user_id, path=path, data=content.encode("utf-8"))
        return {"ok": True, "path": path, "bytes": len(content.encode("utf-8"))}
    raise NameError(f"Unknown sandbox callback: {callback_name}")


async def run_python_sandbox(
    *,
    code: str,
    user_id: UUID,
    workspace_service: WorkspaceService,
    engine: AsyncEngine,
) -> SandboxResult:
    """Run one sandboxed Python snippet under the hard limits above."""

    loop = asyncio.get_running_loop()
    try:
        async with _admission(user_id):
            result = await asyncio.to_thread(
                _run_blocking,
                code=code,
                user_id=user_id,
                workspace_service=workspace_service,
                engine=engine,
                loop=loop,
            )
    except SandboxBusyError:
        return SandboxResult(
            output=f"[{ErrorCode.TOOL_SANDBOX_BUSY.value}] Sandbox capacity is exhausted; "
            "retry shortly.",
            is_error=True,
            code=ErrorCode.TOOL_SANDBOX_BUSY,
        )
    except MontyError as exc:
        message = str(exc)
        lowered = message.lower()
        if "memory limit exceeded" in lowered:
            code_name = ErrorCode.TOOL_EXECUTION_RESOURCE_EXCEEDED
            message = (
                f"Sandbox memory limit exceeded ({SANDBOX_MEMORY_BYTES // (1024 * 1024)} MiB). "
                "Reduce the data size and retry."
            )
        elif "time limit exceeded" in lowered or "timeout" in lowered:
            code_name = ErrorCode.TOOL_EXEC_TIMEOUT
            message = (
                f"Sandbox execution exceeded {SANDBOX_TIMEOUT_SECONDS:g}s. "
                "Break the work into smaller steps."
            )
        else:
            code_name = ErrorCode.TOOL_EXEC_FAILED
        _LOGGER.info("Sandbox execution failed for user %s: %s", user_id, message)
        return SandboxResult(
            output=f"[{code_name.value}] {message}",
            is_error=True,
            code=code_name,
        )
    except Exception:
        _LOGGER.exception("Sandbox crashed for user %s", user_id)
        return SandboxResult(
            output=f"[{ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN.value}] "
            "Sandbox execution failed; inspect the result before retrying.",
            is_error=True,
            code=ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN,
        )
    return result


class CloudSandboxTool(Tool):
    """The ``@sandbox`` cloud Python capability exposed to the agent."""

    routing_mode = ToolRoutingMode.PURE_SERVER

    def __init__(
        self,
        engine: AsyncEngine,
        workspace_service: WorkspaceService,
    ) -> None:
        self._engine = engine
        self._workspace_service = workspace_service

    def name(self) -> str:
        return SANDBOX_TOOL_NAME

    def schema(self) -> dict[str, Any]:
        return {
            "name": SANDBOX_TOOL_NAME,
            "description": (
                "Run Python in the zero-host cloud sandbox (pydantic-monty). No host "
                "environment, files, subprocesses, or sockets are visible; the code can "
                "only use pure Python plus the controlled oo_workspace module: "
                "workspace_read(path) -> str and workspace_write(path, content) -> dict "
                "for the invoking user's Cloud Workspace. Limits: 64 MiB memory, 10s "
                "per execution. Use it for data processing when the user's devices are "
                "offline or the work should not touch a device."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 24_000,
                        "description": "Python source to execute in the sandbox.",
                    },
                },
                "required": ["code"],
                "additionalProperties": False,
            },
        }

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        async with AsyncSession(self._engine, expire_on_commit=False) as db:
            enabled = await load_cloud_sandbox_enabled(db)
        if not enabled:
            return ToolResult(
                content=normalize_tool_result(
                    f"[{ErrorCode.TOOL_NOT_ALLOWED.value}] The cloud sandbox is disabled "
                    "by the administrator."
                ),
                is_error=True,
                code=ErrorCode.TOOL_NOT_ALLOWED,
            )
        code = args.get("code")
        if not isinstance(code, str) or not code.strip():
            return ToolResult(
                content=normalize_tool_result(
                    f"[{ErrorCode.TOOL_INVALID_ARGS.value}] 'code' must be a non-empty string"
                ),
                is_error=True,
                code=ErrorCode.TOOL_INVALID_ARGS,
            )
        result = await run_python_sandbox(
            code=code,
            user_id=ctx.user_id,
            workspace_service=self._workspace_service,
            engine=self._engine,
        )
        return ToolResult(
            content=normalize_tool_result(result.output or "(no output)"),
            is_error=result.is_error,
            code=result.code,
        )
