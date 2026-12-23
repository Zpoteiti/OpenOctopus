"""BaseSandbox cloud execution adapter backed by OpenSandbox.

When ``OVO_OPENSANDBOX_DOMAIN`` is configured, each agent run lazily creates an
isolated container via the OpenSandbox lifecycle API (local or remote server,
with ``use_server_proxy=True`` by default so a small app server can target a
dedicated sandbox host). When ``OVO_OPENSANDBOX_DOMAIN`` is empty,
:func:`create_sandbox` returns ``None`` and cloud execution is gracefully
disabled while S3 workspace file operations and paired-device execution remain
fully operational.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import posixpath
import uuid
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any

from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox
from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.models.execd import RunCommandOpts
from opensandbox.models.filesystem import WriteEntry

from ovo_server.core.config import Settings

logger = logging.getLogger(__name__)

#: Canonical workspace directory inside the sandbox container (matches /workspace/).
SANDBOX_WORKSPACE_DIR = "/workspace"

_MAX_OUTPUT_BYTES = 10 * 1024 * 1024
_MAX_FILE_BYTES = 10 * 1024 * 1024


class SandboxUnavailableError(RuntimeError):
    """Raised when the configured OpenSandbox host cannot be reached."""


def format_sandbox_unavailable_message(reason: str | None = None) -> str:
    """Return an explicit agent-facing message so the model stops retrying execute."""
    detail = f": {reason}" if reason else ""
    return (
        f"Cloud sandbox is temporarily unavailable (sandbox host unreachable{detail}). "
        "Do NOT retry cloud `execute` (without `target_device`) in this turn. Inform the "
        "user that the cloud sandbox is currently offline; `/workspace` file tools still "
        "work, or pass `target_device` to `execute` if a paired device is online."
    )


def _run_sync[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine from a sync context (dedicated thread when a loop runs)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def resolve_sandbox_path(raw_path: str) -> str:
    """Resolve a relative or ``/workspace/...`` path inside ``/workspace``.

    Rejects ``..`` escapes and absolute paths outside ``/workspace``.
    """
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        return SANDBOX_WORKSPACE_DIR
    if cleaned == SANDBOX_WORKSPACE_DIR or cleaned.startswith(f"{SANDBOX_WORKSPACE_DIR}/"):
        candidate = posixpath.normpath(cleaned)
    elif cleaned.startswith("/"):
        candidate = posixpath.normpath(posixpath.join(SANDBOX_WORKSPACE_DIR, cleaned.lstrip("/")))
    else:
        candidate = posixpath.normpath(posixpath.join(SANDBOX_WORKSPACE_DIR, cleaned))
    if candidate != SANDBOX_WORKSPACE_DIR and not candidate.startswith(f"{SANDBOX_WORKSPACE_DIR}/"):
        raise ValueError(f"path escapes the workspace: {raw_path}")
    return candidate


def _format_execution_output(execution: Any) -> tuple[str, int]:
    """Extract combined stdout/stderr text and exit code from an OpenSandbox Execution."""
    chunks: list[str] = []
    logs = getattr(execution, "logs", None)
    if logs is not None:
        stdout_msgs = getattr(logs, "stdout", None) or []
        stderr_msgs = getattr(logs, "stderr", None) or []
        stdout_text = "".join(str(getattr(m, "text", "")) for m in stdout_msgs)
        stderr_text = "".join(str(getattr(m, "text", "")) for m in stderr_msgs)
        if stdout_text:
            chunks.append(stdout_text)
        if stderr_text:
            chunks.append(stderr_text)

    error = getattr(execution, "error", None)
    if error is not None:
        err_name = getattr(error, "name", "") or "Error"
        err_value = getattr(error, "value", "") or ""
        err_tb = getattr(error, "traceback", None) or []
        if err_tb:
            chunks.append("\n".join(str(line) for line in err_tb))
        elif err_value:
            chunks.append(f"{err_name}: {err_value}")
        else:
            chunks.append(str(err_name))

    output = "\n".join(part for part in chunks if part)
    raw_exit = getattr(execution, "exit_code", None)
    if raw_exit is None and error is not None:
        raw_exit = getattr(error, "exit_code", None)
    exit_code = int(raw_exit) if raw_exit is not None else (1 if error is not None else 0)
    return output, exit_code


class OpenSandboxBackend(BaseSandbox):
    """DeepAgents ``BaseSandbox`` backed by an OpenSandbox container.

    The remote container is created lazily on the first execution or file
    transfer call so runs that never invoke ``execute`` incur zero container
    startup cost.
    """

    def __init__(
        self,
        *,
        tenant_id: str,
        settings: Settings,
        sandbox: Any | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self._settings = settings
        self._sandbox: Any | None = sandbox
        self._lock = asyncio.Lock()
        self._workspace_ready = sandbox is not None
        self._unavailable_reason: str | None = None
        self._sandbox_id = f"opensandbox-{tenant_id[:8]}-{uuid.uuid4().hex[:8]}"

    @property
    def id(self) -> str:
        return self._sandbox_id

    @property
    def is_unavailable(self) -> bool:
        return self._unavailable_reason is not None

    def _build_connection_config(self) -> ConnectionConfig:
        api_key = self._settings.opensandbox_api_key.strip()
        headers = {"OPEN-SANDBOX-API-KEY": api_key} if api_key else {}
        return ConnectionConfig(
            domain=self._settings.opensandbox_domain.strip(),
            protocol=self._settings.opensandbox_protocol.strip() or "http",
            api_key=api_key or None,
            use_server_proxy=self._settings.opensandbox_use_server_proxy,
            headers=headers,
            request_timeout=timedelta(seconds=max(30, self._settings.sandbox_timeout_seconds + 10)),
        )

    async def aensure_ready(self) -> None:
        """Verify or lazily create the remote container; raises SandboxUnavailableError."""
        await self._ensure_sandbox()

    async def _ensure_sandbox(self) -> Any:
        if self._unavailable_reason is not None:
            raise SandboxUnavailableError(self._unavailable_reason)
        if self._sandbox is not None and self._workspace_ready:
            return self._sandbox
        async with self._lock:
            if self._unavailable_reason is not None:
                raise SandboxUnavailableError(self._unavailable_reason)
            if self._sandbox is None:
                cfg = self._build_connection_config()
                try:
                    self._sandbox = await Sandbox.create(
                        self._settings.opensandbox_image,
                        timeout=timedelta(seconds=self._settings.opensandbox_ttl_seconds),
                        ready_timeout=timedelta(seconds=30),
                        connection_config=cfg,
                    )
                except Exception as exc:  # noqa: BLE001
                    reason = str(exc).strip() or type(exc).__name__
                    self._unavailable_reason = reason
                    logger.warning(
                        "opensandbox unavailable: domain=%s error=%s",
                        self._settings.opensandbox_domain,
                        reason,
                    )
                    raise SandboxUnavailableError(reason) from exc
            if not self._workspace_ready:
                try:
                    await self._sandbox.files.create_directories(
                        [WriteEntry(path=SANDBOX_WORKSPACE_DIR, mode=755)]
                    )
                except Exception as exc:  # noqa: BLE001 — dir may already exist
                    logger.debug("opensandbox workspace mkdir: %s", exc)
                self._workspace_ready = True
            return self._sandbox

    # -- lifecycle --------------------------------------------------------------

    async def aclose(self) -> None:
        """Kill and close the remote OpenSandbox container (best-effort)."""
        sbx = self._sandbox
        self._sandbox = None
        self._workspace_ready = False
        if sbx is None:
            return
        try:
            kill = getattr(sbx, "kill", None)
            if callable(kill):
                await kill()
        except Exception as exc:  # noqa: BLE001 — best-effort cleanup
            logger.debug("opensandbox kill: %s", exc)
        try:
            close = getattr(sbx, "close", None)
            if callable(close):
                await close()
        except Exception as exc:  # noqa: BLE001 — best-effort cleanup
            logger.debug("opensandbox close: %s", exc)

    def close(self) -> None:
        if self._sandbox is None:
            return
        _run_sync(self.aclose())

    # -- execution --------------------------------------------------------------

    async def aexecute(
        self, command: str, *, timeout: int | None = None
    ) -> ExecuteResponse:
        effective_timeout = (
            min(timeout, self._settings.sandbox_timeout_seconds)
            if timeout is not None and timeout > 0
            else self._settings.sandbox_timeout_seconds
        )
        try:
            sbx = await self._ensure_sandbox()
            execution = await sbx.commands.run(
                command,
                opts=RunCommandOpts(
                    working_directory=SANDBOX_WORKSPACE_DIR,
                    timeout=timedelta(seconds=effective_timeout),
                ),
            )
            output, exit_code = _format_execution_output(execution)
        except SandboxUnavailableError as exc:
            return ExecuteResponse(
                output=format_sandbox_unavailable_message(str(exc)),
                exit_code=1,
                truncated=False,
            )
        except Exception as exc:  # noqa: BLE001 — never leak a 5xx to the agent
            return ExecuteResponse(
                output=f"sandbox error: {exc}",
                exit_code=1,
                truncated=False,
            )

        truncated = len(output) > _MAX_OUTPUT_BYTES
        if truncated:
            output = output[:_MAX_OUTPUT_BYTES]
        return ExecuteResponse(output=output, exit_code=exit_code, truncated=truncated)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return _run_sync(self.aexecute(command, timeout=timeout))

    # -- file transfer ----------------------------------------------------------

    async def aupload_files(
        self, files: list[tuple[str, bytes]]
    ) -> list[FileUploadResponse]:
        if not files:
            return []
        try:
            sbx = await self._ensure_sandbox()
        except Exception as exc:  # noqa: BLE001
            return [FileUploadResponse(path=p, error=f"sandbox error: {exc}") for p, _ in files]

        results: list[FileUploadResponse] = []
        created_dirs: set[str] = {SANDBOX_WORKSPACE_DIR}
        for raw_path, content in files:
            try:
                remote_path = resolve_sandbox_path(raw_path)
            except ValueError as exc:
                results.append(FileUploadResponse(path=raw_path, error=str(exc)))
                continue
            parent = posixpath.dirname(remote_path)
            if parent and parent not in created_dirs:
                try:
                    await sbx.files.create_directories([WriteEntry(path=parent, mode=755)])
                except Exception as exc:  # noqa: BLE001 — parent may exist
                    logger.debug("opensandbox mkdir %s: %s", parent, exc)
                created_dirs.add(parent)
            try:
                await sbx.files.write_file(remote_path, content[:_MAX_FILE_BYTES])
                results.append(FileUploadResponse(path=raw_path, error=None))
            except Exception as exc:  # noqa: BLE001
                results.append(FileUploadResponse(path=raw_path, error=str(exc)))
        return results

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return _run_sync(self.aupload_files(files))

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        if not paths:
            return []
        try:
            sbx = await self._ensure_sandbox()
        except Exception as exc:  # noqa: BLE001
            return [
                FileDownloadResponse(path=p, content=None, error=f"sandbox error: {exc}")
                for p in paths
            ]

        results: list[FileDownloadResponse] = []
        for raw_path in paths:
            try:
                remote_path = resolve_sandbox_path(raw_path)
            except ValueError as exc:
                results.append(FileDownloadResponse(path=raw_path, content=None, error=str(exc)))
                continue
            try:
                data: bytes = await sbx.files.read_bytes(remote_path)
                results.append(
                    FileDownloadResponse(
                        path=raw_path,
                        content=data[:_MAX_FILE_BYTES],
                        error=None,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                lowered = err_msg.lower()
                if "not found" in lowered or "no such file" in lowered or "404" in lowered:
                    err_msg = "file_not_found"
                elif "is a directory" in lowered:
                    err_msg = "is_directory"
                results.append(
                    FileDownloadResponse(path=raw_path, content=None, error=err_msg)
                )
        return results

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return _run_sync(self.adownload_files(paths))


def create_sandbox(tenant_id: str, settings: Settings) -> OpenSandboxBackend | None:
    """Create an OpenSandbox backend when ``OVO_OPENSANDBOX_DOMAIN`` is set.

    Returns ``None`` when unconfigured so cloud execution degrades gracefully
    without blocking S3 workspace file ops or paired-device execution.
    """
    if not settings.opensandbox_domain.strip():
        return None
    return OpenSandboxBackend(tenant_id=tenant_id, settings=settings)
