"""Process-wide shared async HTTP clients managed by application lifespan."""

from __future__ import annotations

import httpx

_shared_http_client: httpx.AsyncClient | None = None


def get_shared_http_client() -> httpx.AsyncClient:
    """Return a shared httpx.AsyncClient with pre-built SSL context and bounded pool.

    Avoids per-request httpx.AsyncClient construction (which synchronously reads
    and parses system CA bundles from disk on the asyncio event loop).
    """
    global _shared_http_client
    if _shared_http_client is None or _shared_http_client.is_closed:
        _shared_http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(
                max_connections=256,
                max_keepalive_connections=64,
                keepalive_expiry=30.0,
            ),
            follow_redirects=False,
            trust_env=False,
        )
    return _shared_http_client


async def close_shared_http_client() -> None:
    global _shared_http_client
    client = _shared_http_client
    _shared_http_client = None
    if client is not None and not client.is_closed:
        await client.aclose()
