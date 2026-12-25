"""DeepAgents ``CompositeBackend`` wiring (Phase 2).

Path contract (blueprint Phase 2 row):

- ``/workspace/*``       -> the team's **S3 workspace** for files and the
  configured **OpenSandbox** container for execution. This
  is the CompositeBackend *default* backend: execution is not path-routable,
  so it always lands here.
- ``/device/<id>/*``     -> that device, **transparently over the NATS Device
  RPC v4 bridge** (file ops + exec), capability-gated and audited by
  ``DeviceRpcService`` on the calling replica.

Both backends implement ``SandboxBackendProtocol`` so the agent's file tools
and the ``execute`` tool work uniformly; device routing requires zero
in-process state — any replica builds the same composite from PostgreSQL +
NATS alone.

Implementation pattern: every operation has one private ``async`` core; the
sync protocol method delegates through :func:`_run_sync`. This keeps the
sync/async pairs DRY and every line within the 100-column gate.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import tempfile
import uuid
from collections.abc import Coroutine, Sequence
from pathlib import Path
from typing import Any, cast

from deepagents.backends.composite import CompositeBackend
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
    SandboxBackendProtocol,
    WriteResult,
)

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.services import cloud_workspace
from ovo_server.services.device_rpc import DeviceRpcService, RpcCallResult
from ovo_server.services.file_paths import PathEscapeError

logger = logging.getLogger(__name__)

#: Upper bound used when an operation needs the WHOLE file (edit/download).
_FULL_READ_LIMIT = 10_000_000

def _run_sync[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine from a sync context (dedicated thread when a loop runs)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _rpc_error_text(result: RpcCallResult) -> str:
    if result.error is not None:
        return f"{result.error.code}: {result.error.message}"
    return "device reported failure"


def _abs_entry_path(path: str) -> str:
    """Normalise an entry path to absolute form.

    ``CompositeBackend`` remaps routed-backend entries as
    ``route_prefix.rstrip('/') + entry_path``, so routed backends (device and
    ``/workspace/``) MUST return absolute entry paths (``/notes.txt``) — the
    remap then yields ``/device/<id>/notes.txt`` / ``/workspace/notes.txt``.
    """
    return path if path.startswith("/") else f"/{path}"


def _map_workspace_read(read: cloud_workspace.WorkspaceRead) -> ReadResult:
    if read.error is not None:
        return ReadResult(error=read.error)
    if read.no_lines_requested:
        return ReadResult(file_data=None, no_lines_requested=True, error=None)
    if read.content is None:
        return ReadResult(file_data=None, error=None)
    return ReadResult(
        file_data=FileData(content=read.content, encoding="utf-8"),
        start_line=read.start_line,
        end_line=read.end_line,
        total_lines=read.total_lines,
        next_offset=read.next_offset,
        no_lines_requested=False,
        error=None,
    )


def _entries_to_file_infos(
    entries: list[cloud_workspace.WorkspaceEntry],
) -> list[FileInfo]:
    return [
        FileInfo(
            path=_abs_entry_path(e.path),
            is_dir=e.is_dir,
            size=e.size,
            modified_at=e.modified_at,
        )
        for e in entries
    ]


def _apply_edit(content: str, old_string: str, new_string: str, replace_all: bool) -> str:
    if replace_all:
        return content.replace(old_string, new_string)
    return content.replace(old_string, new_string, 1)


# ---------------------------------------------------------------------------
# Cloud backend: S3 files + BaseSandbox execution (the default route).
# ---------------------------------------------------------------------------


#: One-liner executed inside the remote sandbox to list regular files under /workspace.
_REMOTE_SYNC_SKIP_DIRS = (
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".git",
    ".cache",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
)
_LIST_REMOTE_WORKSPACE_CMD = (
    "python3 -c 'import json, os; root=\"/workspace\"; "
    f"skip=set({json.dumps(list(_REMOTE_SYNC_SKIP_DIRS))}); "
    "out=[]; "
    "\n"
    "for dp, dirs, fns in os.walk(root):\n"
    "    dirs[:] = [d for d in dirs if d not in skip]\n"
    "    for fn in fns:\n"
    "        p = os.path.join(dp, fn)\n"
    "        if not os.path.islink(p):\n"
    "            out.append(os.path.relpath(p, root))\n"
    "print(json.dumps(sorted(out)))'"
)
_MAX_REMOTE_SYNC_FILES = 100


class CloudBackend(SandboxBackendProtocol):
    """Files live in the team's durable S3 workspace; execution in OpenSandbox."""

    def __init__(
        self,
        *,
        team_id: uuid.UUID,
        settings: Settings,
        sandbox: Any | None,
        shared_workspaces: Sequence[Any] = (),
    ) -> None:
        self._team_id = str(team_id)
        self._settings = settings
        self._sandbox = sandbox
        self._shared_workspaces: tuple[Any, ...] = tuple(shared_workspaces)
        self._backend_id = f"cloud-{uuid.uuid4().hex[:8]}"

    @property
    def id(self) -> str:
        return self._backend_id

    async def aclose(self) -> None:
        sandbox = self._sandbox
        if sandbox is None:
            return
        aclose = getattr(self._sandbox, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
                return
            except Exception as exc:  # noqa: BLE001 — best-effort cleanup
                logger.debug("cloud backend aclose: %s", exc)
                return
        self.close()

    def close(self) -> None:
        sandbox = self._sandbox
        if sandbox is None:
            return
        close = getattr(self._sandbox, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001 — best-effort cleanup
                logger.debug("cloud backend close: %s", exc)

    # -- execution (default route; not path-routable) ---------------------------

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return _run_sync(self.aexecute(command, timeout=timeout))

    async def _hydrate_remote_sandbox(self, sandbox: Any) -> dict[str, bytes]:
        """Copy primary + shared S3 workspaces into ``/workspace`` (ro mounts chmod a-w)."""
        initial_hashes: dict[str, bytes] = {}
        upload_batch: list[tuple[str, bytes]] = []
        with tempfile.TemporaryDirectory(prefix="ovo-s3-hydrate-") as tmp_dir:
            snapshot = await cloud_workspace.hydrate_workspace_from_s3(
                self._settings, self._team_id, tmp_dir
            )
            root = Path(tmp_dir)
            for rel in sorted(snapshot):
                data = (root / rel).read_bytes()
                initial_hashes[rel] = hashlib.sha256(data).digest()
                upload_batch.append((f"/workspace/{rel}", data))

        readonly_dirs: list[str] = []
        for mount in self._shared_workspaces:
            slug = str(mount.slug)
            with tempfile.TemporaryDirectory(prefix="ovo-s3-shared-") as shared_tmp:
                shared_snap = await cloud_workspace.hydrate_prefix_from_s3(
                    self._settings, str(mount.s3_prefix), shared_tmp
                )
                shared_root = Path(shared_tmp)
                for rel in sorted(shared_snap):
                    data = (shared_root / rel).read_bytes()
                    full_rel = f"shared/{slug}/{rel}"
                    initial_hashes[full_rel] = hashlib.sha256(data).digest()
                    upload_batch.append((f"/workspace/{full_rel}", data))
            if bool(mount.read_only):
                readonly_dirs.append(f"/workspace/shared/{slug}")

        if upload_batch:
            aupload = getattr(sandbox, "aupload_files", None)
            if callable(aupload):
                await aupload(upload_batch)
            else:
                await asyncio.to_thread(sandbox.upload_files, upload_batch)

        if readonly_dirs:
            quoted = " ".join(json.dumps(d) for d in readonly_dirs)
            chmod_cmd = f'for d in {quoted}; do [ -e "$d" ] && chmod -R a-w "$d" || true; done'
            aexecute = getattr(sandbox, "aexecute", None)
            try:
                if callable(aexecute):
                    await aexecute(chmod_cmd, timeout=5)
                else:
                    await asyncio.to_thread(sandbox.execute, chmod_cmd, timeout=5)
            except Exception as exc:  # noqa: BLE001 — best-effort POSIX guard
                logger.debug("shared workspace chmod a-w skipped: %s", exc)
        return initial_hashes

    async def _sync_remote_sandbox_to_s3(
        self, sandbox: Any, initial_hashes: dict[str, bytes]
    ) -> None:
        """Upload new or modified files from remote ``/workspace`` back to S3."""
        aexecute = getattr(sandbox, "aexecute", None)
        if callable(aexecute):
            listing = cast(
                ExecuteResponse,
                await aexecute(_LIST_REMOTE_WORKSPACE_CMD, timeout=10),
            )
        else:
            listing = cast(
                ExecuteResponse,
                await asyncio.to_thread(
                    sandbox.execute, _LIST_REMOTE_WORKSPACE_CMD, timeout=10
                ),
            )
        if listing.exit_code != 0 or not listing.output.strip():
            return
        try:
            raw_list = json.loads(listing.output.strip().splitlines()[-1])
        except json.JSONDecodeError:
            return
        if not isinstance(raw_list, list):
            return
        rel_paths = [
            p for p in raw_list if isinstance(p, str) and p and p != "."
        ][:_MAX_REMOTE_SYNC_FILES]
        if not rel_paths:
            return

        remote_paths = [f"/workspace/{rel}" for rel in rel_paths]
        adownload = getattr(sandbox, "adownload_files", None)
        if callable(adownload):
            responses = cast(list[FileDownloadResponse], await adownload(remote_paths))
        else:
            responses = cast(
                list[FileDownloadResponse],
                await asyncio.to_thread(sandbox.download_files, remote_paths),
            )
        shared_by_slug = {str(m.slug): m for m in self._shared_workspaces}
        for rel, resp in zip(rel_paths, responses, strict=False):
            if resp.error is not None or resp.content is None:
                continue
            digest = hashlib.sha256(resp.content).digest()
            if initial_hashes.get(rel) == digest:
                continue
            if rel.startswith("shared/"):
                parts = rel.split("/", 2)
                if len(parts) < 3 or not parts[2]:
                    continue
                mount = shared_by_slug.get(parts[1])
                if mount is None or bool(mount.read_only):
                    continue
                await cloud_workspace.write_prefix_bytes(
                    self._settings, str(mount.s3_prefix), parts[2], resp.content
                )
                continue
            await cloud_workspace.write_bytes(self._settings, self._team_id, rel, resp.content)

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        from ovo_server.agent.sandbox import (
            SandboxUnavailableError,
            format_sandbox_unavailable_message,
        )

        sandbox = self._sandbox
        if sandbox is None:
            return ExecuteResponse(
                output=(
                    "Cloud sandbox execution is disabled (OVO_OPENSANDBOX_DOMAIN is not "
                    "configured). Do NOT retry cloud `execute` (without `target_device`). "
                    "File operations in `/workspace` still work, or pass `target_device` "
                    "to `execute` to run on a paired device."
                ),
                exit_code=1,
                truncated=False,
            )

        aensure_ready = getattr(sandbox, "aensure_ready", None)
        if callable(aensure_ready):
            try:
                await aensure_ready()
            except SandboxUnavailableError as exc:
                return ExecuteResponse(
                    output=format_sandbox_unavailable_message(str(exc)),
                    exit_code=1,
                    truncated=False,
                )

        initial_hashes: dict[str, bytes] = {}
        try:
            initial_hashes = await self._hydrate_remote_sandbox(sandbox)
        except Exception as exc:  # noqa: BLE001 — degrade rather than crash exec
            logger.warning("sandbox S3 hydrate failed: team=%s error=%s", self._team_id, exc)

        aexecute = getattr(sandbox, "aexecute", None)
        if callable(aexecute):
            result = cast(ExecuteResponse, await aexecute(command, timeout=timeout))
        else:
            result = cast(
                ExecuteResponse,
                await asyncio.to_thread(sandbox.execute, command, timeout=timeout),
            )

        if not getattr(sandbox, "is_unavailable", False):
            try:
                await self._sync_remote_sandbox_to_s3(sandbox, initial_hashes)
            except Exception as exc:  # noqa: BLE001
                logger.warning("sandbox S3 sync failed: team=%s error=%s", self._team_id, exc)
        return result

    # -- files (S3 workspace) -----------------------------------------------------

    async def _als(self, path: str) -> LsResult:
        try:
            entries = await cloud_workspace.list_directory(
                self._settings, self._team_id, path
            )
        except PathEscapeError as exc:
            return LsResult(entries=[], error=str(exc))
        return LsResult(entries=_entries_to_file_infos(entries), error=None)

    def ls(self, path: str) -> LsResult:
        return _run_sync(self._als(path))

    async def als(self, path: str) -> LsResult:
        return await self._als(path)

    async def _aread(self, file_path: str, offset: int, limit: int) -> ReadResult:
        from pathlib import Path

        from ovo_server.services.document_parser import (
            RICH_DOCUMENT_EXTS,
            parse_document_bytes,
        )

        ext = Path(file_path).suffix.lower()
        if ext in RICH_DOCUMENT_EXTS:
            data, err = await cloud_workspace.read_bytes(self._settings, self._team_id, file_path)
            if err is not None or data is None:
                return ReadResult(error=err or "file_not_found")
            try:
                parsed = await parse_document_bytes(data, ext)
            except Exception as exc:  # noqa: BLE001
                return ReadResult(error=f"document_parse_failed: {exc}")
            lines = parsed.splitlines()
            total = len(lines)
            if limit == 0:
                return ReadResult(file_data=None, no_lines_requested=True)
            selected = lines[offset : offset + limit]
            if not selected:
                return ReadResult(file_data=None, no_lines_requested=False)
            next_offset = offset + len(selected) if offset + len(selected) < total else None
            return ReadResult(
                file_data={"content": "\n".join(selected), "encoding": "utf-8"},
                start_line=offset + 1,
                end_line=offset + len(selected),
                total_lines=total,
                next_offset=next_offset,
                no_lines_requested=False,
                error=None,
            )
        read = await cloud_workspace.read_file(
            self._settings, self._team_id, file_path, offset, limit
        )
        return _map_workspace_read(read)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return _run_sync(self._aread(file_path, offset, limit))

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return await self._aread(file_path, offset, limit)

    async def _awrite(self, file_path: str, content: str) -> WriteResult:
        error = await cloud_workspace.write_file(
            self._settings, self._team_id, file_path, content
        )
        return WriteResult(path=file_path, error=error)

    def write(self, file_path: str, content: str) -> WriteResult:
        return _run_sync(self._awrite(file_path, content))

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return await self._awrite(file_path, content)

    async def _aedit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool
    ) -> EditResult:
        read = await cloud_workspace.read_file(
            self._settings, self._team_id, file_path, 0, _FULL_READ_LIMIT
        )
        if read.error == "file_not_found":
            return EditResult(path=file_path, error="file_not_found", occurrences=0)
        if read.error is not None or read.content is None:
            return EditResult(path=file_path, error=read.error or "read_failed", occurrences=0)
        occurrences = read.content.count(old_string)
        if occurrences == 0:
            return EditResult(path=file_path, error="old_string_not_found", occurrences=0)
        if occurrences > 1 and not replace_all:
            return EditResult(
                path=file_path,
                error=(
                    f"old_string matched {occurrences} times; "
                    "pass replace_all=true or more context"
                ),
                occurrences=occurrences,
            )
        updated = _apply_edit(read.content, old_string, new_string, replace_all)
        error = await cloud_workspace.write_file(
            self._settings, self._team_id, file_path, updated
        )
        return EditResult(path=file_path, occurrences=occurrences, error=error)

    def edit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return _run_sync(self._aedit(file_path, old_string, new_string, replace_all))

    async def aedit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return await self._aedit(file_path, old_string, new_string, replace_all)

    async def _adelete(self, file_path: str) -> DeleteResult:
        exists = await cloud_workspace.file_exists(self._settings, self._team_id, file_path)
        if not exists:
            return DeleteResult(path=file_path, error="file_not_found")
        error = await cloud_workspace.delete_file(self._settings, self._team_id, file_path)
        return DeleteResult(path=file_path, error=error)

    def delete(self, file_path: str) -> DeleteResult:
        return _run_sync(self._adelete(file_path))

    async def adelete(self, file_path: str) -> DeleteResult:
        return await self._adelete(file_path)

    async def _aglob(self, pattern: str, path: str | None) -> GlobResult:
        matches, truncated = await cloud_workspace.glob_workspace(
            self._settings, self._team_id, pattern, path
        )
        return GlobResult(
            matches=_entries_to_file_infos(matches), truncated=truncated, error=None
        )

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        return _run_sync(self._aglob(pattern, path))

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        return await self._aglob(pattern, path)

    async def _agrep(
        self,
        pattern: str,
        path: str | None,
        glob: str | None,
        max_count: int | None,
        ignore_case: bool,
    ) -> GrepResult:
        matches = await cloud_workspace.grep_workspace(
            self._settings,
            self._team_id,
            pattern,
            path,
            glob,
            max_count or 200,
            ignore_case,
        )
        return GrepResult(
            matches=[
                GrepMatch(
                    path=_abs_entry_path(str(m["path"])),
                    line=int(m["line"]),
                    text=str(m["text"]),
                )
                for m in matches
            ],
            truncated=False,
            error=None,
        )

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 — protocol signature
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        return _run_sync(self._agrep(pattern, path, glob, max_count, ignore_case))

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 — protocol signature
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        return await self._agrep(pattern, path, glob, max_count, ignore_case)

    async def _aupload(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        results: list[FileUploadResponse] = []
        for raw_path, content in files:
            error = await cloud_workspace.write_bytes(
                self._settings,
                self._team_id,
                raw_path,
                content,
            )
            results.append(FileUploadResponse(path=raw_path, error=error))
        return results

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return _run_sync(self._aupload(files))

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return await self._aupload(files)

    async def _adownload(self, paths: list[str]) -> list[FileDownloadResponse]:
        results: list[FileDownloadResponse] = []
        for raw_path in paths:
            raw, error = await cloud_workspace.read_bytes(
                self._settings, self._team_id, raw_path
            )
            if error is not None or raw is None:
                results.append(
                    FileDownloadResponse(
                        path=raw_path, content=None, error=error or "read_failed"
                    )
                )
            else:
                results.append(FileDownloadResponse(path=raw_path, content=raw, error=None))
        return results

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return _run_sync(self._adownload(paths))

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return await self._adownload(paths)


# ---------------------------------------------------------------------------
# Device backend: every op travels the NATS Device RPC v4 bridge.
# ---------------------------------------------------------------------------


class DeviceBackend(SandboxBackendProtocol):
    """Routes file/exec ops to one paired device through ``DeviceRpcService``."""

    def __init__(
        self,
        *,
        device_id: uuid.UUID,
        team_id: uuid.UUID,
        device_name: str,
        rpc: DeviceRpcService,
        user_id: uuid.UUID | None = None,
    ) -> None:
        self._device_id = device_id
        self._team_id = team_id
        self._device_name = device_name
        self._rpc = rpc
        self._user_id = user_id
        self._backend_id = f"device-{device_id.hex[:8]}"

    @property
    def id(self) -> str:
        return self._backend_id

    async def _call(self, op: str, payload: dict[str, Any]) -> RpcCallResult:
        return await self._rpc.call(
            team_id=self._team_id,
            device_id=self._device_id,
            op=op,
            payload=payload,
            user_id=self._user_id,
        )

    # -- execution ---------------------------------------------------------------

    async def _aexecute(self, command: str, timeout: int | None) -> ExecuteResponse:
        payload: dict[str, Any] = {"command": command}
        if timeout is not None:
            payload["timeout"] = timeout
        result = await self._call("exec.run", payload)
        if not result.ok:
            return ExecuteResponse(output=_rpc_error_text(result), exit_code=127, truncated=False)
        return ExecuteResponse(
            output=str(result.result.get("output", "")),
            exit_code=int(result.result.get("exit_code", 0)),
            truncated=bool(result.result.get("truncated", False)),
        )

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return _run_sync(self._aexecute(command, timeout))

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return await self._aexecute(command, timeout)

    # -- files ---------------------------------------------------------------------

    async def _als(self, path: str) -> LsResult:
        result = await self._call("file.list", {"path": path})
        if not result.ok:
            return LsResult(entries=[], error=_rpc_error_text(result))
        entries = [
            FileInfo(
                path=_abs_entry_path(str(entry.get("path", ""))),
                is_dir=bool(entry.get("is_dir", False)),
                size=int(entry.get("size", 0)),
                modified_at=str(entry.get("modified_at", "")),
            )
            for entry in result.result.get("entries", [])
        ]
        return LsResult(entries=entries, error=None)

    def ls(self, path: str) -> LsResult:
        return _run_sync(self._als(path))

    async def als(self, path: str) -> LsResult:
        return await self._als(path)

    async def _aread(self, file_path: str, offset: int, limit: int) -> ReadResult:
        result = await self._call(
            "file.read", {"path": file_path, "offset": offset, "limit": limit}
        )
        if not result.ok:
            return ReadResult(error=_rpc_error_text(result))
        file_data_raw = result.result.get("file_data")
        if file_data_raw is None:
            return ReadResult(
                file_data=None,
                no_lines_requested=bool(result.result.get("no_lines_requested", False)),
                error=None,
            )
        return ReadResult(
            file_data=FileData(
                content=str(file_data_raw.get("content", "")),
                encoding=str(file_data_raw.get("encoding", "utf-8")),
            ),
            start_line=result.result.get("start_line"),
            end_line=result.result.get("end_line"),
            total_lines=result.result.get("total_lines"),
            next_offset=result.result.get("next_offset"),
            no_lines_requested=False,
            error=None,
        )

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return _run_sync(self._aread(file_path, offset, limit))

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return await self._aread(file_path, offset, limit)

    async def aweb_fetch(self, url: str) -> Any:
        return await self._call("web.fetch", {"url": url})

    async def _awrite(self, file_path: str, content: str) -> WriteResult:
        result = await self._call("file.write", {"path": file_path, "content": content})
        if not result.ok:
            return WriteResult(path=file_path, error=_rpc_error_text(result))
        return WriteResult(path=file_path, error=result.result.get("error"))

    def write(self, file_path: str, content: str) -> WriteResult:
        return _run_sync(self._awrite(file_path, content))

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return await self._awrite(file_path, content)

    async def _aedit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool
    ) -> EditResult:
        read = await self._aread(file_path, 0, _FULL_READ_LIMIT)
        if read.error == "file_not_found":
            return EditResult(path=file_path, error="file_not_found", occurrences=0)
        if read.error is not None or read.file_data is None:
            return EditResult(path=file_path, error=read.error or "read_failed", occurrences=0)
        content = str(read.file_data.get("content", ""))
        occurrences = content.count(old_string)
        if occurrences == 0:
            return EditResult(path=file_path, error="old_string_not_found", occurrences=0)
        updated = _apply_edit(content, old_string, new_string, replace_all)
        write_result = await self._awrite(file_path, updated)
        if write_result.error is not None:
            return EditResult(
                path=file_path, occurrences=occurrences, error=write_result.error
            )
        return EditResult(path=file_path, occurrences=occurrences, error=None)

    def edit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return _run_sync(self._aedit(file_path, old_string, new_string, replace_all))

    async def aedit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return await self._aedit(file_path, old_string, new_string, replace_all)

    async def _adelete(self, file_path: str) -> DeleteResult:
        result = await self._call("file.delete", {"path": file_path})
        if not result.ok:
            return DeleteResult(path=file_path, error=_rpc_error_text(result))
        return DeleteResult(path=file_path, error=result.result.get("error"))

    def delete(self, file_path: str) -> DeleteResult:
        return _run_sync(self._adelete(file_path))

    async def adelete(self, file_path: str) -> DeleteResult:
        return await self._adelete(file_path)

    async def _aglob(self, pattern: str, path: str | None) -> GlobResult:
        payload: dict[str, Any] = {"pattern": pattern}
        if path is not None:
            payload["path"] = path
        result = await self._call("file.glob", payload)
        if not result.ok:
            return GlobResult(matches=[], truncated=False, error=_rpc_error_text(result))
        matches = [
            FileInfo(
                path=_abs_entry_path(str(entry.get("path", ""))),
                is_dir=False,
                size=int(entry.get("size", 0)),
                modified_at=str(entry.get("modified_at", "")),
            )
            for entry in result.result.get("matches", [])
        ]
        truncated = bool(result.result.get("truncated", False))
        return GlobResult(matches=matches, truncated=truncated, error=None)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        return _run_sync(self._aglob(pattern, path))

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        return await self._aglob(pattern, path)

    async def _agrep(
        self,
        pattern: str,
        path: str | None,
        glob: str | None,
        max_count: int | None,
        ignore_case: bool,
    ) -> GrepResult:
        payload: dict[str, Any] = {"pattern": pattern}
        if path is not None:
            payload["path"] = path
        if glob is not None:
            payload["glob"] = glob
        if max_count is not None:
            payload["max_count"] = max_count
        if ignore_case:
            payload["ignore_case"] = True
        result = await self._call("file.grep", payload)
        if not result.ok:
            return GrepResult(matches=[], truncated=False, error=_rpc_error_text(result))
        matches = [
            GrepMatch(
                path=_abs_entry_path(str(m.get("path", ""))),
                line=int(m.get("line", 0)),
                text=str(m.get("text", "")),
            )
            for m in result.result.get("matches", [])
        ]
        truncated = bool(result.result.get("truncated", False))
        return GrepResult(matches=matches, truncated=truncated, error=None)

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 — protocol signature
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        return _run_sync(self._agrep(pattern, path, glob, max_count, ignore_case))

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 — protocol signature
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        return await self._agrep(pattern, path, glob, max_count, ignore_case)

    async def _aupload(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        results: list[FileUploadResponse] = []
        for raw_path, content in files:
            result = await self._call(
                "file.write",
                {"path": raw_path, "content": content.decode("utf-8", errors="replace")},
            )
            error = _rpc_error_text(result) if not result.ok else None
            results.append(FileUploadResponse(path=raw_path, error=error))
        return results

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return _run_sync(self._aupload(files))

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return await self._aupload(files)

    async def _adownload(self, paths: list[str]) -> list[FileDownloadResponse]:
        results: list[FileDownloadResponse] = []
        for raw_path in paths:
            result = await self._call(
                "file.read", {"path": raw_path, "offset": 0, "limit": _FULL_READ_LIMIT}
            )
            if not result.ok:
                results.append(
                    FileDownloadResponse(path=raw_path, content=None, error=_rpc_error_text(result))
                )
                continue
            file_data = result.result.get("file_data") or {}
            content = str(file_data.get("content", "")).encode("utf-8")
            results.append(FileDownloadResponse(path=raw_path, content=content, error=None))
        return results

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return _run_sync(self._adownload(paths))

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return await self._adownload(paths)


# ---------------------------------------------------------------------------
# Factory.
# ---------------------------------------------------------------------------


async def build_composite_backend(
    database: Database,
    bus: NatsBus,
    settings: Settings,
    team_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
) -> CompositeBackend:
    """Build the per-run CompositeBackend.

    Routes are rebuilt from PostgreSQL on every run (zero in-process state):
    - ``/workspace/`` -> active team/org S3 workspace + OpenSandbox (also default).
    - ``/personal/`` -> caller's personal S3 workspace (when inside an org).
    - ``/device/<id>/`` -> Invoker Union devices (3-tier role gated via RPC).
    """

    from ovo_server.agent.sandbox import (
        SharedWorkspaceMount,
        create_sandbox,
        safe_tenant_subpath,
    )
    from ovo_server.services.device_service import (
        list_accessible_devices,
        list_devices_for_invoker,
    )
    from ovo_server.services.team_service import get_personal_team
    from ovo_server.services.workspace_service import list_workspaces_for_user

    personal_team_id: uuid.UUID | None = None
    shared_mounts: list[SharedWorkspaceMount] = []
    primary_prefix = f"workspaces/{team_id}"
    async with database.session() as session:
        if user_id is not None:
            pairs = await list_devices_for_invoker(session, user_id=user_id, team_id=team_id)
            devices = [(row.id, row.name) for row, _role in pairs]
            personal = await get_personal_team(session, user_id=user_id)
            if personal is not None and personal.id != team_id:
                personal_team_id = personal.id
            ws_pairs = await list_workspaces_for_user(session, user_id=user_id)
            used_slugs: set[str] = set()
            for ws, role in ws_pairs:
                ws_prefix = ws.s3_prefix.strip().strip("/")
                if ws_prefix == primary_prefix:
                    continue
                base_slug = safe_tenant_subpath(ws.name.lower().replace(" ", "-"))[:40]
                slug = base_slug
                if slug in used_slugs:
                    slug = f"{base_slug}-{str(ws.id)[:6]}"
                used_slugs.add(slug)
                shared_mounts.append(
                    SharedWorkspaceMount(
                        slug=slug,
                        workspace_id=str(ws.id),
                        s3_prefix=ws.s3_prefix,
                        read_only=(role == "viewer"),
                    )
                )
        else:
            device_rows = await list_accessible_devices(session, team_id)
            devices = [(row.id, row.name) for row in device_rows]

    rpc = DeviceRpcService(database, bus, settings)
    cloud = CloudBackend(
        team_id=team_id,
        settings=settings,
        sandbox=create_sandbox(
            tenant_id=str(team_id),
            settings=settings,
            shared_workspaces=shared_mounts,
        ),
        shared_workspaces=shared_mounts,
    )
    routes: dict[str, Any] = {"/workspace/": cloud}
    if personal_team_id is not None:
        routes["/personal/"] = CloudBackend(
            team_id=personal_team_id,
            settings=settings,
            sandbox=create_sandbox(tenant_id=str(personal_team_id), settings=settings),
        )
    for device_id, device_name in devices:
        routes[f"/device/{device_id}/"] = DeviceBackend(
            device_id=device_id,
            team_id=team_id,
            device_name=device_name,
            rpc=rpc,
            user_id=user_id,
        )
    from ovo_server.agent.skills_loader import (
        BUILTIN_SKILLS_DIR,
        BUILTIN_SKILLS_ROUTE,
        ReadOnlySkillsBackend,
    )

    if BUILTIN_SKILLS_DIR.is_dir():
        routes[BUILTIN_SKILLS_ROUTE] = ReadOnlySkillsBackend(BUILTIN_SKILLS_DIR)
    return CompositeBackend(default=cloud, routes=routes)
