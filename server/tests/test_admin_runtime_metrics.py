"""Tests for GET /api/admin/runtime-metrics and KeyedLockManager."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from openctopus_server.api.admin.metrics import router as metrics_router
from openctopus_server.async_utils import KeyedLockManager
from openctopus_server.auth.dependencies import require_admin_short
from openctopus_server.errors.http import register_error_handler


async def test_admin_runtime_metrics_requires_admin_and_returns_live_snapshot() -> None:
    app = FastAPI()
    app.include_router(metrics_router)
    register_error_handler(app)

    fake_pool = SimpleNamespace(
        size=lambda: 20,
        checkedin=lambda: 18,
        checkedout=lambda: 2,
        overflow=lambda: 0,
    )
    app.state.chat_runtime = SimpleNamespace(
        engine=SimpleNamespace(pool=fake_pool),
        _states={uuid4(): object(), uuid4(): object()},
        _agent_runs={"run-1": object()},
        _live_web_streams=3,
        _providers={("openai", "gpt", "k", "u"): object()},
        device_registry=SimpleNamespace(
            _store=SimpleNamespace(connections={uuid4(): object()}),
            pending_count=4,
            transfers=SimpleNamespace(
                active_slots=1,
                _admission=SimpleNamespace(active_count=1, waiting_count=2),
            ),
        ),
    )
    app.state.server_mcp_supervisor = SimpleNamespace(
        _entries={"a": object(), "b": object()},
        _runs={(uuid4(), uuid4()): 1},
    )
    app.state.channel_runtime = SimpleNamespace(
        _entries={
            "discord": SimpleNamespace(online=True),
            "telegram": SimpleNamespace(online=False),
            "slack": SimpleNamespace(online=False),
        }
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Unauthenticated request rejected.
        unauth = await client.get("/api/admin/runtime-metrics")
        assert unauth.status_code == 401

        # Authenticated admin receives complete runtime metrics.
        app.dependency_overrides[require_admin_short] = lambda: SimpleNamespace(
            id=uuid4(),
            is_admin=True,
        )
        resp = await client.get("/api/admin/runtime-metrics")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["threads"]["python_active"] >= 1
        assert body["asyncio_tasks"] >= 1
        assert body["memory"]["rss_bytes"] is None or body["memory"]["rss_bytes"] > 0
        assert body["db_pool"] == {
            "size": 20,
            "checked_in": 18,
            "checked_out": 2,
            "overflow": 0,
        }
        assert body["chat"] == {
            "active_sessions": 2,
            "active_runs": 1,
            "live_web_streams": 3,
            "cached_providers": 1,
        }
        assert body["devices"] == {
            "online_devices": 1,
            "pending_calls": 4,
            "active_transfers": 1,
            "transfer_admission_active": 1,
            "transfer_admission_waiting": 2,
        }
        assert body["mcp"] == {"pooled_clients": 2, "active_runs": 1}
        assert body["channels"] == {"configured_adapters": 3, "online_adapters": 1}


async def test_keyed_lock_manager_serializes_and_evicts_on_normal_and_cancelled_exit() -> None:
    locks: KeyedLockManager[str] = KeyedLockManager()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with locks.hold("k1"):
            entered.set()
            await release.wait()

    async def waiter() -> None:
        async with locks.hold("k1"):
            pass

    t1 = asyncio.create_task(holder())
    await entered.wait()
    t2 = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    assert locks.size == 1

    # Cancel queued waiter before acquiring; refcount must stay clean.
    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2
    assert locks.size == 1

    release.set()
    await t1
    assert locks.size == 0
    assert locks.entry_count == 0

    # hold_many acquires deterministically without deadlocking on reversed key order.
    async with locks.hold_many(("b", "a", "b")):
        assert locks.size == 2
    assert locks.size == 0
