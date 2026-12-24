"""Process-wide pooled ``httpx.AsyncClient`` lifecycle helpers.

Reusing a shared connection pool avoids repeated TCP/TLS handshakes across
webhook replies, OAuth exchanges, Turnstile checks, and email delivery, while
staying safe across pytest event loops by binding each cached client to its
running loop.
"""

from __future__ import annotations

import asyncio
import contextlib

import httpx

_DEFAULT_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20)
_DEFAULT_TIMEOUT = httpx.Timeout(15.0)

_clients: dict[bool, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}


def get_http_client(*, follow_redirects: bool = False) -> httpx.AsyncClient:
    """Return a shared pooled ``httpx.AsyncClient`` for the current event loop."""
    loop = asyncio.get_running_loop()
    entry = _clients.get(follow_redirects)
    if entry is not None:
        cached_loop, client = entry
        if cached_loop is loop and not client.is_closed:
            return client
    client = httpx.AsyncClient(
        timeout=_DEFAULT_TIMEOUT,
        limits=_DEFAULT_LIMITS,
        follow_redirects=follow_redirects,
    )
    _clients[follow_redirects] = (loop, client)
    return client


async def close_http_clients() -> None:
    """Close all cached pooled HTTP clients (called during ASGI lifespan shutdown)."""
    entries = list(_clients.values())
    _clients.clear()
    for _, client in entries:
        if not client.is_closed:
            with contextlib.suppress(Exception):
                await client.aclose()
