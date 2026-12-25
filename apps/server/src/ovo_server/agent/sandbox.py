"""BaseSandbox cloud execution adapter backed by OpenSandbox.

When ``OVO_OPENSANDBOX_DOMAIN`` is configured, each agent run lazily acquires an
isolated container via the OpenSandbox lifecycle API (local or remote server,
with ``use_server_proxy=True`` by default so a small app server can target a
dedicated sandbox host).

Process-wide pooling (:class:`SandboxPool`):
- Reuses warm per-tenant containers across consecutive agent runs instead of
  destroying them on every run exit.
- Renews container TTL on reuse and bounds concurrent containers via
  ``OVO_OPENSANDBOX_MAX_ACTIVE`` with LRU eviction of idle containers.
- When ``OVO_OPENSANDBOX_WORKSPACE_ROOT`` is configured, mounts
  ``{root}/{tenant_id}`` at ``/workspace`` via OpenSandbox host volumes so
  workspace files and installed state persist across TTL evictions; when empty,
  gracefully falls back to S3 hydrate/sync only.

When ``OVO_OPENSANDBOX_DOMAIN`` is empty, :func:`create_sandbox` returns
``None`` and cloud execution is gracefully disabled while S3 workspace file
operations and paired-device execution remain fully operational.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import logging
import posixpath
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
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
from opensandbox.models.sandboxes import Host, NetworkPolicy, NetworkRule, Volume

from ovo_server.core.config import Settings

logger = logging.getLogger(__name__)

#: Canonical workspace directory inside the sandbox container (matches /workspace/).
SANDBOX_WORKSPACE_DIR = "/workspace"

_MAX_OUTPUT_BYTES = 10 * 1024 * 1024
_MAX_FILE_BYTES = 10 * 1024 * 1024
_SAFE_SUBPATH_RE = re.compile(r"[^A-Za-z0-9._-]+")


class SandboxUnavailableError(RuntimeError):
    """Raised when the configured OpenSandbox host cannot be reached or is full."""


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


def safe_tenant_subpath(tenant_id: str) -> str:
    """Return a single collision-resistant safe path segment derived from ``tenant_id``."""
    raw = tenant_id.strip()
    cleaned = _SAFE_SUBPATH_RE.sub("_", raw).strip("._")
    cleaned = cleaned.replace("..", "_")
    if not cleaned:
        return "default"
    if cleaned != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        return f"{cleaned}-{digest}"
    return cleaned


#: Private, loopback, CGNAT/Tailscale, and cloud-metadata CIDRs blocked from sandbox egress.
DEFAULT_EGRESS_DENY_CIDRS: tuple[str, ...] = (
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",
    "169.254.0.0/16",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
)


def build_default_egress_policy() -> NetworkPolicy:
    """Build default OpenSandbox egress policy blocking private/metadata/Tailscale ranges."""
    return NetworkPolicy(
        defaultAction="allow",
        egress=[NetworkRule(action="deny", target=cidr) for cidr in DEFAULT_EGRESS_DENY_CIDRS],
    )


def mounts_signature(shared_workspaces: Sequence[SharedWorkspaceMount]) -> str:
    """Return a deterministic signature over shared workspace mounts and read-only flags."""
    if not shared_workspaces:
        return ""
    canonical = sorted(
        (m.slug, m.workspace_id, m.s3_prefix, bool(m.read_only)) for m in shared_workspaces
    )
    payload = "|".join(f"{s}:{w}:{p}:{'ro' if ro else 'rw'}" for s, w, p, ro in canonical)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class SharedWorkspaceMount:
    """Metadata for a shared cloud workspace mounted under ``/workspace/shared/<slug>``."""

    slug: str
    workspace_id: str
    s3_prefix: str
    read_only: bool = True


def build_workspace_volumes(
    tenant_id: str,
    settings: Settings,
    shared_workspaces: Sequence[SharedWorkspaceMount] = (),
) -> list[Volume] | None:
    """Build OpenSandbox host-volume mounts for ``/workspace`` and shared workspaces."""
    root = settings.opensandbox_workspace_root.strip()
    if not root:
        return None
    volumes = [
        Volume(
            name="workspace",
            host=Host(path=root),
            mountPath=SANDBOX_WORKSPACE_DIR,
            subPath=safe_tenant_subpath(tenant_id),
            readOnly=False,
        )
    ]
    for idx, mount in enumerate(shared_workspaces):
        safe_slug = safe_tenant_subpath(mount.slug)
        volumes.append(
            Volume(
                name=f"shared-{idx}-{safe_slug[:24]}",
                host=Host(path=root),
                mountPath=f"{SANDBOX_WORKSPACE_DIR}/shared/{safe_slug}",
                subPath=safe_tenant_subpath(mount.workspace_id),
                readOnly=mount.read_only,
            )
        )
    return volumes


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


async def _destroy_remote_sandbox(sbx: Any) -> None:
    """Kill and close a remote OpenSandbox handle (best-effort)."""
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


@dataclass
class _PooledSandboxEntry:
    pool_key: str
    tenant_id: str
    sandbox: Any
    created_at: float
    last_used_at: float
    last_renewed_at: float
    ttl_seconds: int
    workspace_ids: frozenset[str] = frozenset()
    workspace_ready: bool = False
    active_refs: int = 0


def _make_pool_key(
    tenant_id: str, shared_workspaces: Sequence[SharedWorkspaceMount] = ()
) -> str:
    sig = mounts_signature(shared_workspaces)
    return f"{tenant_id}:{sig}" if sig else tenant_id


class SandboxPool:
    """Process-wide warm pool of per-tenant OpenSandbox containers.

    Keeps warm containers keyed by ``(tenant_id, shared_workspaces_signature)``
    so shared-workspace permission changes never reuse stale mounts. Uses
    per-key locks for remote ``renew()`` / ``create_fn()`` calls so slow
    container startups never block other tenants, and guarantees cleanup of
    reaped/evicted containers via ``try...finally``.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock: Callable[[], float] = clock or time.monotonic
        self._entries: dict[str, _PooledSandboxEntry] = {}
        self._key_locks: dict[str, asyncio.Lock] = {}
        self._inflight_creations = 0
        self._lock = asyncio.Lock()

    @property
    def size(self) -> int:
        return len(self._entries)

    def _is_expired(self, entry: _PooledSandboxEntry, now: float) -> bool:
        return entry.active_refs == 0 and (now - entry.last_used_at) >= entry.ttl_seconds

    async def _get_key_lock(self, pool_key: str) -> asyncio.Lock:
        async with self._lock:
            lock = self._key_locks.get(pool_key)
            if lock is None:
                lock = asyncio.Lock()
                self._key_locks[pool_key] = lock
            return lock

    async def acquire(
        self,
        tenant_id: str,
        settings: Settings,
        create_fn: Callable[[], Awaitable[Any]],
        *,
        shared_workspaces: Sequence[SharedWorkspaceMount] = (),
    ) -> tuple[Any, bool]:
        """Return ``(sandbox, workspace_ready)`` for ``(tenant_id, shared_workspaces)``."""
        to_destroy: list[Any] = []
        ttl_seconds = max(30, int(settings.opensandbox_ttl_seconds))
        max_active = int(settings.opensandbox_max_active)
        pool_key = _make_pool_key(tenant_id, shared_workspaces)
        ws_ids = frozenset(m.workspace_id for m in shared_workspaces)
        key_lock = await self._get_key_lock(pool_key)

        try:
            async with key_lock:
                candidate: _PooledSandboxEntry | None = None
                need_renew = False
                now = self._clock()

                # Step 1: fast dict check & expired reap under global lock.
                async with self._lock:
                    now = self._clock()
                    expired_keys = [
                        k for k, entry in self._entries.items() if self._is_expired(entry, now)
                    ]
                    for k in expired_keys:
                        to_destroy.append(self._entries.pop(k).sandbox)

                    existing = self._entries.get(pool_key)
                    if existing is not None:
                        existing.ttl_seconds = ttl_seconds
                        need_renew = (now - existing.last_renewed_at) >= max(
                            1.0, ttl_seconds / 3.0
                        )
                        existing.active_refs += 1
                        existing.last_used_at = now
                        candidate = existing

                # Step 2: renew outside global lock so other tenants are never blocked.
                if candidate is not None:
                    renew_ok = True
                    if need_renew:
                        renew = getattr(candidate.sandbox, "renew", None)
                        if callable(renew):
                            try:
                                await renew(timedelta(seconds=ttl_seconds))
                                candidate.last_renewed_at = self._clock()
                            except Exception as exc:  # noqa: BLE001
                                logger.info(
                                    "opensandbox pool renew failed, recreating: tenant=%s error=%s",
                                    tenant_id,
                                    exc,
                                )
                                renew_ok = False
                        else:
                            candidate.last_renewed_at = self._clock()

                    if renew_ok:
                        return (candidate.sandbox, candidate.workspace_ready)

                    async with self._lock:
                        cur = self._entries.get(pool_key)
                        if cur is candidate:
                            self._entries.pop(pool_key, None)
                            to_destroy.append(candidate.sandbox)

                # Step 3: reserve capacity under global lock, then create outside global lock.
                reserved = False
                async with self._lock:
                    if (
                        max_active > 0
                        and (len(self._entries) + self._inflight_creations) >= max_active
                    ):
                        idle_candidates = sorted(
                            (e for e in self._entries.values() if e.active_refs == 0),
                            key=lambda e: e.last_used_at,
                        )
                        while (
                            len(self._entries) + self._inflight_creations
                        ) >= max_active and idle_candidates:
                            victim = idle_candidates.pop(0)
                            self._entries.pop(victim.pool_key, None)
                            to_destroy.append(victim.sandbox)
                            logger.info(
                                "opensandbox pool LRU evicted idle container: tenant=%s",
                                victim.tenant_id,
                            )
                        if (len(self._entries) + self._inflight_creations) >= max_active:
                            raise SandboxUnavailableError(
                                f"sandbox pool at capacity ({max_active} active)"
                            )
                    self._inflight_creations += 1
                    reserved = True

                try:
                    sbx = await create_fn()
                except Exception:
                    if reserved:
                        async with self._lock:
                            self._inflight_creations = max(0, self._inflight_creations - 1)
                    raise

                created_now = self._clock()
                async with self._lock:
                    self._inflight_creations = max(0, self._inflight_creations - 1)
                    self._entries[pool_key] = _PooledSandboxEntry(
                        pool_key=pool_key,
                        tenant_id=tenant_id,
                        sandbox=sbx,
                        created_at=created_now,
                        last_used_at=created_now,
                        last_renewed_at=created_now,
                        ttl_seconds=ttl_seconds,
                        workspace_ids=ws_ids,
                        workspace_ready=False,
                        active_refs=1,
                    )
                return (sbx, False)
        finally:
            for victim_sbx in to_destroy:
                await _destroy_remote_sandbox(victim_sbx)

    async def mark_workspace_ready(
        self,
        tenant_id: str,
        sandbox: Any,
        *,
        shared_workspaces: Sequence[SharedWorkspaceMount] = (),
    ) -> None:
        pool_key = _make_pool_key(tenant_id, shared_workspaces)
        async with self._lock:
            entry = self._entries.get(pool_key)
            if entry is not None and entry.sandbox is sandbox:
                entry.workspace_ready = True

    async def release(
        self,
        tenant_id: str,
        sandbox: Any,
        *,
        shared_workspaces: Sequence[SharedWorkspaceMount] = (),
    ) -> None:
        """Mark the tenant's pooled container as idle without killing it."""
        pool_key = _make_pool_key(tenant_id, shared_workspaces)
        async with self._lock:
            entry = self._entries.get(pool_key)
            if entry is not None and entry.sandbox is sandbox:
                entry.active_refs = max(0, entry.active_refs - 1)
                entry.last_used_at = self._clock()

    async def evict(self, tenant_id: str, sandbox: Any | None = None) -> None:
        """Force-evict and destroy all pooled containers belonging to ``tenant_id``."""
        victims: list[Any] = []
        async with self._lock:
            keys = [
                k
                for k, entry in self._entries.items()
                if entry.tenant_id == tenant_id
                and (sandbox is None or entry.sandbox is sandbox)
            ]
            for k in keys:
                victims.append(self._entries.pop(k).sandbox)
        for victim in victims:
            await _destroy_remote_sandbox(victim)

    async def evict_workspace(self, workspace_id: str) -> int:
        """Force-evict all pooled containers that mount ``workspace_id``."""
        victims: list[Any] = []
        async with self._lock:
            keys = [
                k
                for k, entry in self._entries.items()
                if workspace_id in entry.workspace_ids or entry.tenant_id == workspace_id
            ]
            for k in keys:
                victims.append(self._entries.pop(k).sandbox)
        for victim in victims:
            await _destroy_remote_sandbox(victim)
        return len(victims)

    async def shutdown(self) -> None:
        """Destroy every container currently held in the pool."""
        async with self._lock:
            victims = [entry.sandbox for entry in self._entries.values()]
            self._entries.clear()
            self._key_locks.clear()
        for victim in victims:
            await _destroy_remote_sandbox(victim)


_default_pool = SandboxPool()


def get_sandbox_pool() -> SandboxPool:
    """Return the process-wide :class:`SandboxPool` singleton."""
    return _default_pool


async def shutdown_sandbox_pool() -> None:
    """Destroy all pooled OpenSandbox containers (called on server shutdown)."""
    await _default_pool.shutdown()


def reset_sandbox_pool(*, clock: Callable[[], float] | None = None) -> SandboxPool:
    """Replace the global pool (intended for unit tests)."""
    global _default_pool
    _default_pool = SandboxPool(clock=clock)
    return _default_pool


class OpenSandboxBackend(BaseSandbox):
    """DeepAgents ``BaseSandbox`` backed by an OpenSandbox container.

    The remote container is acquired lazily on the first execution or file
    transfer call so runs that never invoke ``execute`` incur zero container
    startup cost. When constructed with a :class:`SandboxPool`, containers are
    reused across runs and released (rather than killed) on :meth:`aclose`.
    """

    def __init__(
        self,
        *,
        tenant_id: str,
        settings: Settings,
        sandbox: Any | None = None,
        pool: SandboxPool | None = None,
        shared_workspaces: Sequence[SharedWorkspaceMount] = (),
    ) -> None:
        self._tenant_id = tenant_id
        self._settings = settings
        self._sandbox: Any | None = sandbox
        self._pool: SandboxPool | None = pool if sandbox is None else None
        self._shared_workspaces: tuple[SharedWorkspaceMount, ...] = tuple(shared_workspaces)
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

    async def _create_remote_sandbox(self) -> Any:
        cfg = self._build_connection_config()
        volumes = build_workspace_volumes(self._tenant_id, self._settings, self._shared_workspaces)
        kwargs: dict[str, Any] = {
            "timeout": timedelta(seconds=self._settings.opensandbox_ttl_seconds),
            "ready_timeout": timedelta(seconds=30),
            "connection_config": cfg,
            "network_policy": build_default_egress_policy(),
        }
        if volumes:
            kwargs["volumes"] = volumes
        return await Sandbox.create(self._settings.opensandbox_image, **kwargs)

    async def aensure_ready(self) -> None:
        """Verify or lazily acquire the remote container; raises SandboxUnavailableError."""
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
                try:
                    if self._pool is not None:
                        self._sandbox, self._workspace_ready = await self._pool.acquire(
                            self._tenant_id,
                            self._settings,
                            self._create_remote_sandbox,
                            shared_workspaces=self._shared_workspaces,
                        )
                    else:
                        self._sandbox = await self._create_remote_sandbox()
                except SandboxUnavailableError as exc:
                    self._unavailable_reason = str(exc)
                    raise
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
                if self._pool is not None:
                    await self._pool.mark_workspace_ready(
                        self._tenant_id,
                        self._sandbox,
                        shared_workspaces=self._shared_workspaces,
                    )
            return self._sandbox

    # -- lifecycle --------------------------------------------------------------

    async def aclose(self) -> None:
        """Release a pooled container back to the pool, or kill a standalone one."""
        sbx = self._sandbox
        self._sandbox = None
        self._workspace_ready = False
        if sbx is None:
            return
        if self._pool is not None:
            await self._pool.release(
                self._tenant_id, sbx, shared_workspaces=self._shared_workspaces
            )
            return
        await _destroy_remote_sandbox(sbx)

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


def create_sandbox(
    tenant_id: str,
    settings: Settings,
    *,
    shared_workspaces: Sequence[SharedWorkspaceMount] = (),
) -> OpenSandboxBackend | None:
    """Create an OpenSandbox backend when ``OVO_OPENSANDBOX_DOMAIN`` is set.

    Uses the process-wide :class:`SandboxPool` when
    ``settings.opensandbox_pool_enabled`` is ``True`` so consecutive runs for
    the same tenant reuse a warm container instead of recreating it every run.
    Returns ``None`` when unconfigured so cloud execution degrades gracefully
    without blocking S3 workspace file ops or paired-device execution.
    """
    if not settings.opensandbox_domain.strip():
        return None
    pool = get_sandbox_pool() if settings.opensandbox_pool_enabled else None
    return OpenSandboxBackend(
        tenant_id=tenant_id,
        settings=settings,
        pool=pool,
        shared_workspaces=shared_workspaces,
    )
