"""Dedicated tiny CPU executor isolated from asyncio's default thread pool."""

from __future__ import annotations

import asyncio
import socket
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

from openctopus_server.async_utils import await_future_cancellation_safe

CPU_POOL_MAX_WORKERS = 4
DNS_POOL_MAX_WORKERS = 4

_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None
_dns_executor: ThreadPoolExecutor | None = None


def get_cpu_executor() -> ThreadPoolExecutor:
    global _executor
    with _lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=CPU_POOL_MAX_WORKERS,
                thread_name_prefix="oo-cpu-",
            )
        return _executor


def get_dns_executor() -> ThreadPoolExecutor:
    global _dns_executor
    with _lock:
        if _dns_executor is None:
            _dns_executor = ThreadPoolExecutor(
                max_workers=DNS_POOL_MAX_WORKERS,
                thread_name_prefix="oo-dns-",
            )
        return _dns_executor


async def resolve_dns_async(hostname: str, port: int) -> list[str]:
    """Resolve TCP addresses on an isolated tiny DNS pool so hung resolvers cannot starve asyncio."""
    loop = asyncio.get_running_loop()
    records = await loop.run_in_executor(
        get_dns_executor(),
        partial(
            socket.getaddrinfo,
            hostname,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        ),
    )
    return [str(record[4][0]) for record in records]


async def run_cpu[T](function: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Run bounded CPU-bound work off the event loop in the isolated CPU pool."""
    loop = asyncio.get_running_loop()
    call = partial(function, *args, **kwargs) if (args or kwargs) else function
    return await loop.run_in_executor(get_cpu_executor(), call)


async def run_cpu_cancellation_safe[T](
    function: Callable[..., T], /, *args: Any, **kwargs: Any
) -> T:
    """Run CPU work on the isolated CPU pool and wait cleanly through cancellation."""
    loop = asyncio.get_running_loop()
    call = partial(function, *args, **kwargs) if (args or kwargs) else function
    worker = loop.run_in_executor(get_cpu_executor(), call)
    return await await_future_cancellation_safe(worker)


async def shutdown_cpu_pool() -> None:
    global _executor, _dns_executor
    with _lock:
        executor = _executor
        _executor = None
        dns_executor = _dns_executor
        _dns_executor = None
    if executor is not None:
        executor.shutdown(wait=True, cancel_futures=False)
    if dns_executor is not None:
        dns_executor.shutdown(wait=False, cancel_futures=True)
