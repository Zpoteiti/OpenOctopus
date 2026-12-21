"""BaseSandbox cloud sandbox adapters (Phase 1 default: ``pydantic-monty``).

Iron laws honoured here:

- **Zero host access by default**: sandboxed Python runs inside a Monty worker
  with no ``os`` handler, no env leakage, no subprocess, no socket. The only
  host surface is the instance's own workspace directory, mounted read-write.
- **Hard limits**: 64 MiB memory ceiling and a 10 s wall clock per feed,
  enforced inside the worker plus a client-side ``request_timeout`` backstop.
- **Concurrency semaphore**: a bounded semaphore gates executions per process;
  the Monty worker pool caps live workers and recycles them periodically so a
  leaked or compromised worker cannot serve forever.
- **Per-tenant isolation**: every execution checks out a dedicated worker
  session and prints are collected per call; file workspaces are per sandbox
  instance (per session/tenant), never shared across tenants.
- **Provider slot**: ``monty`` is implemented; ``docker | daytona | e2b |
  modal`` are declared slots for future phases (same ``BaseSandbox`` contract).
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    ExecuteResponse,
    FileData,
    FileDownloadResponse,
    FileInfo,
    FileUploadResponse,
    GlobResult,
    GrepMatch,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.sandbox import BaseSandbox
from pydantic_monty import (
    CollectString,
    Monty,
    MontyCrashedError,
    MontyRuntimeError,
    MountDir,
    ResourceLimits,
)

from ovo_server.core.config import Settings

logger = logging.getLogger(__name__)

# Provider slot — same BaseSandbox contract for every backend.
SANDBOX_PROVIDERS: tuple[str, ...] = ("monty", "docker", "daytona", "e2b", "modal")

# Cap on grep/ls output volume (matches the protocol's defaults closely).
_MAX_LIST_ENTRIES = 500
_MAX_GREP_MATCHES = 200
_MAX_FILE_BYTES = 10 * 1024 * 1024


# ---------------------------------------------------------------------------
# Process-wide Monty worker pool (infrastructure, not session state).
# ---------------------------------------------------------------------------


class MontyPoolHolder:
    """Lazily opens one shared Monty worker pool per process.

    The pool is infrastructure (like the DB engine pool): workers are checked
    out per execution and returned afterwards, so tenants never share a worker
    concurrently and the process never accumulates per-session state.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: Monty | None = None
        self._lock = threading.Lock()
        self._semaphore = threading.BoundedSemaphore(settings.sandbox_max_concurrency)

    @property
    def semaphore(self) -> threading.BoundedSemaphore:
        return self._semaphore

    def get(self) -> Monty:
        with self._lock:
            if self._pool is None:
                pool = Monty(
                    min_processes=1,
                    max_processes=self._settings.sandbox_max_processes,
                    request_timeout=float(self._settings.sandbox_timeout_seconds) + 2.0,
                    max_checkouts_per_worker=100,
                )
                pool.__enter__()
                self._pool = pool
                logger.info(
                    "Monty worker pool opened (max_processes=%d)",
                    self._settings.sandbox_max_processes,
                )
            return self._pool

    def close(self) -> None:
        with self._lock:
            if self._pool is not None:
                try:
                    self._pool.__exit__(None, None, None)
                except Exception as exc:  # noqa: BLE001 — best-effort shutdown
                    logger.debug("Monty pool close: %s", exc)
                self._pool = None


_pool_holder: MontyPoolHolder | None = None
_pool_holder_lock = threading.Lock()


def get_pool_holder(settings: Settings) -> MontyPoolHolder:
    global _pool_holder
    with _pool_holder_lock:
        if _pool_holder is None:
            _pool_holder = MontyPoolHolder(settings)
        return _pool_holder


def reset_pool_holder() -> None:
    """Test seam: drop the process-wide holder (closes the pool if open)."""
    global _pool_holder
    with _pool_holder_lock:
        if _pool_holder is not None:
            _pool_holder.close()
        _pool_holder = None


# ---------------------------------------------------------------------------
# The pydantic-monty sandbox.
# ---------------------------------------------------------------------------


class PydanticMontySandbox(BaseSandbox):
    """Zero-host Python execution sandbox backed by ``pydantic-monty``.

    File operations (``ls``/``read``/``write``/``edit``/``delete``/``glob``/
    ``grep``/upload/download) are served server-side against the instance's
    dedicated workspace directory. ``execute`` runs Python inside a Monty
    worker with hard memory/time limits and the workspace mounted read-write —
    nothing else on the host is reachable.
    """

    def __init__(
        self,
        *,
        tenant_id: str,
        settings: Settings,
        pool: Monty | None = None,
        workspace: Path | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self._settings = settings
        self._pool = pool if pool is not None else get_pool_holder(settings).get()
        self._workspace = Path(
            workspace
            if workspace is not None
            else tempfile.mkdtemp(prefix=f"ovo-sbx-{tenant_id[:8]}-")
        )
        self._workspace.mkdir(parents=True, exist_ok=True)
        # Share the process-wide concurrency semaphore across sandbox instances.
        self._semaphore = get_pool_holder(settings).semaphore
        self._limits = ResourceLimits(
            max_memory=settings.sandbox_max_memory_bytes,
            max_feed_duration_secs=float(settings.sandbox_timeout_seconds),
            max_turn_duration_secs=float(settings.sandbox_timeout_seconds),
            max_total_sleep_secs=float(settings.sandbox_timeout_seconds),
        )
        self._sandbox_id = f"monty-{tenant_id[:8]}-{uuid.uuid4().hex[:8]}"

    # -- identity ---------------------------------------------------------------

    @property
    def id(self) -> str:
        return self._sandbox_id

    @property
    def workspace(self) -> Path:
        return self._workspace

    def close(self) -> None:
        """Remove the workspace directory (the shared pool stays open)."""
        shutil.rmtree(self._workspace, ignore_errors=True)

    # -- execution ---------------------------------------------------------------

    def execute(
        self, command: str, *, timeout: int | None = None
    ) -> ExecuteResponse:
        """Run Python code inside a Monty worker (no host access).

        ``command`` is a Python program — not a shell command. The instance
        workspace is mounted at ``/workspace`` (read-write) so agent-written
        files are visible to sandbox code; everything else on the host stays
        unreachable.
        """
        collector = CollectString(max_bytes=_MAX_FILE_BYTES)
        effective_timeout = (
            float(min(timeout, self._settings.sandbox_timeout_seconds))
            if timeout is not None and timeout > 0
            else float(self._settings.sandbox_timeout_seconds)
        )
        limits = ResourceLimits(
            max_memory=self._settings.sandbox_max_memory_bytes,
            max_feed_duration_secs=effective_timeout,
            max_turn_duration_secs=effective_timeout,
            max_total_sleep_secs=effective_timeout,
        )
        try:
            with (
                self._semaphore,
                self._pool.checkout(limits=limits) as session,
                MountDir(
                    host_path=str(self._workspace),
                    virtual_path="/workspace",
                    mode="read-write",
                ) as mount,
            ):
                session.feed_run(
                    command,
                    print_callback=collector,
                    mount=mount,
                    cwd="/workspace",
                )
            # QA P2-4: ``str(collector)`` yields the raw repr
            # ``CollectString(output='...')`` which leaked into chat text; the
            # ``.output`` property is the collected stdout string itself.
            output = collector.output
            exit_code = 0
        except MontyRuntimeError as exc:
            output = str(exc)
            exit_code = 1
        except MontyCrashedError as exc:
            output = f"sandbox worker crashed or timed out: {exc}"
            exit_code = 1
        except Exception as exc:  # noqa: BLE001 — never leak a 5xx to the agent
            output = f"sandbox error: {exc}"
            exit_code = 1

        truncated = len(output) > _MAX_FILE_BYTES
        return ExecuteResponse(output=output, exit_code=exit_code, truncated=truncated)

    # -- file transfer -------------------------------------------------------------

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        results: list[FileUploadResponse] = []
        for raw_path, content in files:
            try:
                target = self._resolve(raw_path)
            except ValueError as exc:
                results.append(FileUploadResponse(path=raw_path, error=str(exc)))
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content[:_MAX_FILE_BYTES])
            results.append(FileUploadResponse(path=raw_path, error=None))
        return results

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        results: list[FileDownloadResponse] = []
        for raw_path in paths:
            try:
                target = self._resolve(raw_path)
            except ValueError as exc:
                results.append(FileDownloadResponse(path=raw_path, error=str(exc)))
                continue
            if not target.exists():
                results.append(
                    FileDownloadResponse(path=raw_path, content=None, error="file_not_found")
                )
                continue
            if target.is_dir():
                results.append(
                    FileDownloadResponse(path=raw_path, content=None, error="is_directory")
                )
                continue
            results.append(
                FileDownloadResponse(
                    path=raw_path, content=target.read_bytes()[:_MAX_FILE_BYTES], error=None
                )
            )
        return results

    # -- server-side filesystem operations ----------------------------------------

    def _resolve(self, raw_path: str) -> Path:
        """Resolve a sandbox path inside the workspace, rejecting escapes.

        Absolute paths, ``..`` segments and symlinks pointing outside the
        workspace are refused — the workspace root is the trust boundary.
        """
        root = self._workspace.resolve()
        cleaned = raw_path.strip().lstrip("/")
        candidate = (root / cleaned).resolve()
        if candidate != root and not candidate.is_relative_to(root):
            raise ValueError(f"path escapes the workspace: {raw_path}")
        return candidate

    def ls(self, path: str) -> LsResult:
        try:
            target = self._resolve(path)
        except ValueError as exc:
            return LsResult(entries=[], error=str(exc))
        if not target.exists():
            return LsResult(entries=[], error="file_not_found")
        if not target.is_dir():
            return LsResult(entries=[], error="is_directory")
        entries: list[FileInfo] = []
        for child in sorted(target.iterdir()):
            stat = child.stat()
            entries.append(
                FileInfo(
                    path=str(child.relative_to(self._workspace)),
                    is_dir=child.is_dir(),
                    size=stat.st_size,
                    modified_at=_iso_mtime(stat.st_mtime),
                )
            )
            if len(entries) >= _MAX_LIST_ENTRIES:
                break
        return LsResult(entries=entries, error=None)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        try:
            target = self._resolve(file_path)
        except ValueError as exc:
            return ReadResult(error=str(exc))
        if not target.exists():
            return ReadResult(error="file_not_found")
        if target.is_dir():
            return ReadResult(error="is_directory")
        text = target.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)

        if limit == 0:
            # Contract: an uninspected window carries no pagination fields.
            return ReadResult(file_data=None, no_lines_requested=True, error=None)

        selected = lines[offset : offset + limit]
        if not selected:
            # Offset past the end: empty window, pagination left unset.
            return ReadResult(file_data=None, error=None)

        return ReadResult(
            file_data=FileData(content="\n".join(selected), encoding="utf-8"),
            start_line=offset + 1,  # 1-indexed per the protocol contract
            end_line=offset + len(selected),
            total_lines=total,
            next_offset=offset + len(selected) if offset + len(selected) < total else None,
            no_lines_requested=False,
            error=None,
        )

    def write(self, file_path: str, content: str) -> WriteResult:
        try:
            target = self._resolve(file_path)
        except ValueError as exc:
            return WriteResult(path=file_path, error=str(exc))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return WriteResult(path=file_path, error=None)

    def edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        try:
            target = self._resolve(file_path)
        except ValueError as exc:
            return EditResult(path=file_path, error=str(exc))
        if not target.exists():
            return EditResult(path=file_path, error="file_not_found", occurrences=0)
        content = target.read_text(encoding="utf-8", errors="replace")
        occurrences = content.count(old_string)
        if occurrences == 0:
            return EditResult(path=file_path, error="old_string_not_found", occurrences=0)
        if replace_all:
            updated = content.replace(old_string, new_string)
        else:
            updated = content.replace(old_string, new_string, 1)
        target.write_text(updated, encoding="utf-8")
        return EditResult(path=file_path, occurrences=occurrences, error=None)

    def delete(self, file_path: str) -> DeleteResult:
        try:
            target = self._resolve(file_path)
        except ValueError as exc:
            return DeleteResult(path=file_path, error=str(exc))
        if not target.exists():
            return DeleteResult(path=file_path, error="file_not_found")
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return DeleteResult(path=file_path, error=None)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        try:
            root = self._resolve(path) if path else self._workspace
        except ValueError as exc:
            return GlobResult(matches=[], truncated=False, error=str(exc))
        if not root.exists() or not root.is_dir():
            return GlobResult(matches=[], truncated=False, error="file_not_found")
        matches: list[FileInfo] = []
        truncated = False
        for candidate in sorted(root.rglob(pattern)):
            if candidate.is_file():
                stat = candidate.stat()
                matches.append(
                    FileInfo(
                        path=str(candidate.relative_to(self._workspace)),
                        is_dir=False,
                        size=stat.st_size,
                        modified_at=_iso_mtime(stat.st_mtime),
                    )
                )
                if len(matches) >= _MAX_LIST_ENTRIES:
                    truncated = True
                    break
        return GlobResult(matches=matches, truncated=truncated, error=None)

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 — protocol signature
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        import re

        try:
            root = self._resolve(path) if path else self._workspace
        except ValueError:
            return GrepResult(matches=[], truncated=False)
        if not root.exists() or not root.is_dir():
            return GrepResult(matches=[], truncated=False)

        try:
            regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            return GrepResult(matches=[], truncated=False, error=f"bad pattern: {exc}")

        limit = max_count or _MAX_GREP_MATCHES
        matches: list[GrepMatch] = []
        truncated = False
        candidates = root.rglob(glob or "*")
        for candidate in sorted(candidates):
            if not candidate.is_file():
                continue
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    matches.append(
                        GrepMatch(
                            path=str(candidate.relative_to(self._workspace)),
                            line=line_no,
                            text=line,
                        )
                    )
                    if len(matches) >= limit:
                        truncated = True
                        break
            if truncated:
                break
        return GrepResult(matches=matches, truncated=truncated, error=None)


def _iso_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=UTC).isoformat()


# ---------------------------------------------------------------------------
# Provider factory.
# ---------------------------------------------------------------------------


class UnsupportedProviderError(Exception):
    """The configured provider slot exists but has no implementation yet."""


def create_sandbox(tenant_id: str, settings: Settings) -> BaseSandbox:
    """Instantiate the configured sandbox provider for a tenant/session.

    ``monty`` is implemented (Phase 1). ``docker``/``daytona``/``e2b``/``modal``
    are declared slots honouring the same ``BaseSandbox`` contract (Phase 3+);
    selecting one raises ``UnsupportedProviderError`` until implemented.
    """
    provider = settings.sandbox_provider
    if provider == "monty":
        return PydanticMontySandbox(tenant_id=tenant_id, settings=settings)
    if provider in SANDBOX_PROVIDERS:
        raise UnsupportedProviderError(
            f"sandbox provider '{provider}' is a declared slot without an "
            "implementation yet (monty is the only implemented provider)"
        )
    raise UnsupportedProviderError(
        f"unknown sandbox provider '{provider}' (expected one of {SANDBOX_PROVIDERS})"
    )
