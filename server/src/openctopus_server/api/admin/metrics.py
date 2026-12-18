"""Admin runtime observability endpoint for process, pool, and orchestrator metrics."""

from __future__ import annotations

import asyncio
import os
import resource
import sys
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from openctopus_server.auth.dependencies import require_admin_short
from openctopus_server.config import get_settings
from openctopus_server.db.engine import get_engine
from openctopus_server.db.models import User
from openctopus_server.devices.dependencies import get_device_registry

router = APIRouter(prefix="/api/admin/runtime-metrics", tags=["Admin"])


class ThreadMetrics(BaseModel):
    python_active: int
    os_threads: int | None
    names: list[str] = []


class MemoryMetrics(BaseModel):
    rss_bytes: int | None
    rss_mib: float | None


class DbPoolMetrics(BaseModel):
    size: int
    checked_in: int
    checked_out: int
    overflow: int


class ChatMetrics(BaseModel):
    active_sessions: int
    active_runs: int
    live_web_streams: int
    cached_providers: int


class DeviceMetrics(BaseModel):
    online_devices: int
    pending_calls: int
    active_transfers: int
    transfer_admission_active: int
    transfer_admission_waiting: int


class McpMetrics(BaseModel):
    pooled_clients: int
    active_runs: int


class ChannelMetrics(BaseModel):
    configured_adapters: int
    online_adapters: int


class BrowserMetrics(BaseModel):
    active_sessions: int
    waiting_sessions: int
    max_concurrency: int


class RuntimeMetrics(BaseModel):
    threads: ThreadMetrics
    asyncio_tasks: int
    memory: MemoryMetrics
    open_fds: int | None
    db_pool: DbPoolMetrics
    chat: ChatMetrics
    devices: DeviceMetrics
    mcp: McpMetrics
    channels: ChannelMetrics
    browser: BrowserMetrics


def _read_proc_status() -> tuple[int | None, int | None]:
    """Read live OS thread count and VmRSS bytes from Linux /proc/self/status."""
    status_path = Path("/proc/self/status")
    os_threads: int | None = None
    rss_bytes: int | None = None
    try:
        for line in status_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("Threads:"):
                os_threads = int(line.split(":", 1)[1].strip())
            elif line.startswith("VmRSS:"):
                parts = line.split(":", 1)[1].strip().split()
                if parts:
                    rss_bytes = int(parts[0]) * 1024
    except (OSError, ValueError):
        pass
    if rss_bytes is None:
        try:
            usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            rss_bytes = int(usage) if sys.platform == "darwin" else int(usage) * 1024
        except Exception:
            rss_bytes = None
    return os_threads, rss_bytes


def _read_open_fds() -> int | None:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return None


def _pool_metrics(engine: Any) -> DbPoolMetrics:
    pool = getattr(engine, "pool", None)
    size_fn = getattr(pool, "size", None)
    checkedin_fn = getattr(pool, "checkedin", None)
    checkedout_fn = getattr(pool, "checkedout", None)
    overflow_fn = getattr(pool, "overflow", None)
    return DbPoolMetrics(
        size=int(size_fn()) if callable(size_fn) else 0,
        checked_in=int(checkedin_fn()) if callable(checkedin_fn) else 0,
        checked_out=int(checkedout_fn()) if callable(checkedout_fn) else 0,
        overflow=int(overflow_fn()) if callable(overflow_fn) else 0,
    )


def collect_runtime_metrics(request: Request) -> RuntimeMetrics:
    """Capture a lightweight point-in-time snapshot of orchestrator resource usage."""
    os_threads, rss_bytes = _read_proc_status()
    rss_mib = round(rss_bytes / (1024 * 1024), 2) if rss_bytes is not None else None

    state = request.app.state
    runtime = getattr(state, "chat_runtime", None)
    chat_metrics = ChatMetrics(
        active_sessions=len(getattr(runtime, "_states", {})),
        active_runs=len(getattr(runtime, "_agent_runs", {})),
        live_web_streams=int(getattr(runtime, "_live_web_streams", 0)),
        cached_providers=len(getattr(runtime, "_providers", {})),
    )

    registry = getattr(runtime, "device_registry", None) or get_device_registry()
    store = getattr(registry, "_store", None)
    transfers = getattr(registry, "transfers", None)
    admission = getattr(transfers, "_admission", None)
    device_metrics = DeviceMetrics(
        online_devices=len(getattr(store, "connections", {})),
        pending_calls=int(getattr(registry, "pending_count", 0)),
        active_transfers=int(getattr(transfers, "active_slots", 0)),
        transfer_admission_active=int(getattr(admission, "active_count", 0)),
        transfer_admission_waiting=int(getattr(admission, "waiting_count", 0)),
    )

    mcp_supervisor = getattr(state, "server_mcp_supervisor", None)
    mcp_metrics = McpMetrics(
        pooled_clients=len(getattr(mcp_supervisor, "_entries", {})),
        active_runs=len(getattr(mcp_supervisor, "_runs", {})),
    )

    channel_manager = getattr(state, "channel_runtime", None)
    channel_entries = getattr(channel_manager, "_entries", {})
    channel_metrics = ChannelMetrics(
        configured_adapters=len(channel_entries),
        online_adapters=sum(
            1 for entry in channel_entries.values() if bool(getattr(entry, "online", False))
        ),
    )

    browser_admission = getattr(runtime, "browser_admission", None)
    if browser_admission is None:
        browser_admission = getattr(state, "browser_admission", None)
    browser_metrics = BrowserMetrics(
        active_sessions=int(getattr(browser_admission, "active_sessions", 0)),
        waiting_sessions=int(getattr(browser_admission, "waiting_sessions", 0)),
        max_concurrency=int(
            getattr(browser_admission, "max_concurrency", get_settings().browser_max_concurrency)
        ),
    )

    engine = getattr(runtime, "engine", None) or get_engine()
    return RuntimeMetrics(
        threads=ThreadMetrics(
            python_active=threading.active_count(),
            os_threads=os_threads,
            names=sorted(t.name for t in threading.enumerate()),
        ),
        asyncio_tasks=len(asyncio.all_tasks()),
        memory=MemoryMetrics(rss_bytes=rss_bytes, rss_mib=rss_mib),
        open_fds=_read_open_fds(),
        db_pool=_pool_metrics(engine),
        chat=chat_metrics,
        devices=device_metrics,
        mcp=mcp_metrics,
        channels=channel_metrics,
        browser=browser_metrics,
    )


@router.get("", response_model=RuntimeMetrics)
async def get_runtime_metrics(
    request: Request,
    _admin: User = Depends(require_admin_short),
) -> RuntimeMetrics:
    """Return live process, pool, session, device, MCP, and channel runtime metrics."""
    return collect_runtime_metrics(request)
