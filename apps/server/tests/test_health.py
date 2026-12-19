"""FastAPI probe tests: /health and /ready against the real stack."""

from __future__ import annotations

import asyncio
import socket

import httpx
import uvicorn

from ovo_server.main import create_app


async def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_health_and_ready_return_200() -> None:
    """Liveness + readiness both 200 with real PG17+pgvector and NATS JetStream."""
    port = await _free_port()
    config = uvicorn.Config(
        create_app(),
        host="127.0.0.1",
        port=port,
        loop="uvloop",
        log_level="warning",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.05)

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=15.0
        ) as client:
            health = await client.get("/health")
            assert health.status_code == 200, health.text
            body = health.json()
            assert body["status"] == "ok"
            assert body["service"]

            ready = await client.get("/ready")
            assert ready.status_code == 200, ready.text
            body = ready.json()
            assert body["status"] == "ready"
            assert body["checks"]["postgres"] == "ok"
            assert body["checks"]["nats_connected"] is True
            assert body["checks"]["jetstream"] == "ok"
    finally:
        server.should_exit = True
        await task
