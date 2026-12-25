"""Regression tests for Batch 4B OpenSandbox pool concurrency & isolation fixes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from ovo_server.agent.sandbox import (
    DEFAULT_EGRESS_DENY_CIDRS,
    SandboxPool,
    SharedWorkspaceMount,
    build_default_egress_policy,
)
from ovo_server.core.config import Settings
from ovo_server.services import cloud_workspace


class _FakeSandbox:
    def __init__(self, name: str) -> None:
        self.name = name
        self.killed = False
        self.closed = False

    async def kill(self) -> None:
        self.killed = True

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_sandbox_pool_create_does_not_block_other_tenants() -> None:
    pool = SandboxPool()
    settings = Settings(opensandbox_max_active=4, opensandbox_ttl_seconds=600)
    tenant_a_started = asyncio.Event()
    release_tenant_a = asyncio.Event()

    async def slow_create_a() -> _FakeSandbox:
        tenant_a_started.set()
        await release_tenant_a.wait()
        return _FakeSandbox("sbx-a")

    async def fast_create_b() -> _FakeSandbox:
        return _FakeSandbox("sbx-b")

    task_a = asyncio.create_task(pool.acquire("tenant-a", settings, slow_create_a))
    await tenant_a_started.wait()

    # Tenant B must acquire without waiting on Tenant A's slow create_fn.
    sbx_b, _ = await asyncio.wait_for(
        pool.acquire("tenant-b", settings, fast_create_b), timeout=1.0
    )
    assert sbx_b.name == "sbx-b"

    release_tenant_a.set()
    sbx_a, _ = await asyncio.wait_for(task_a, timeout=1.0)
    assert sbx_a.name == "sbx-a"
    await pool.shutdown()


@pytest.mark.asyncio
async def test_sandbox_pool_separates_shared_workspace_permissions_and_evicts() -> None:
    pool = SandboxPool()
    settings = Settings(opensandbox_max_active=4, opensandbox_ttl_seconds=600)
    rw_mount = [
        SharedWorkspaceMount(
            slug="team-docs", workspace_id="ws-1", s3_prefix="ws/1/", read_only=False
        )
    ]
    ro_mount = [
        SharedWorkspaceMount(
            slug="team-docs", workspace_id="ws-1", s3_prefix="ws/1/", read_only=True
        )
    ]

    sbx_rw, _ = await pool.acquire(
        "tenant-1", settings, lambda: _async_return(_FakeSandbox("rw")), shared_workspaces=rw_mount
    )
    await pool.release("tenant-1", sbx_rw, shared_workspaces=rw_mount)

    sbx_ro, _ = await pool.acquire(
        "tenant-1", settings, lambda: _async_return(_FakeSandbox("ro")), shared_workspaces=ro_mount
    )
    assert sbx_ro is not sbx_rw
    assert sbx_ro.name == "ro"

    evicted = await pool.evict_workspace("ws-1")
    assert evicted == 2
    assert sbx_rw.killed and sbx_ro.killed
    assert pool.size == 0


@pytest.mark.asyncio
async def test_sandbox_pool_destroys_expired_even_when_create_fails() -> None:
    now = [100.0]
    pool = SandboxPool(clock=lambda: now[0])
    settings = Settings(opensandbox_max_active=2, opensandbox_ttl_seconds=60)

    old_sbx = _FakeSandbox("old")
    await pool.acquire("tenant-old", settings, lambda: _async_return(old_sbx))
    await pool.release("tenant-old", old_sbx)

    # Advance past TTL so tenant-old is queued into to_destroy.
    now[0] = 200.0

    async def failing_create() -> _FakeSandbox:
        raise RuntimeError("remote boom")

    with pytest.raises(RuntimeError, match="remote boom"):
        await pool.acquire("tenant-new", settings, failing_create)

    assert old_sbx.killed is True
    assert old_sbx.closed is True


def test_default_egress_policy_blocks_metadata_and_private_ranges() -> None:
    policy = build_default_egress_policy()
    assert policy.default_action == "allow"
    targets = {rule.target for rule in (policy.egress or []) if rule.action == "deny"}
    for cidr in DEFAULT_EGRESS_DENY_CIDRS:
        assert cidr in targets
    assert "169.254.0.0/16" in targets
    assert "100.64.0.0/10" in targets


@pytest.mark.asyncio
async def test_sync_workspace_to_s3_skips_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    (ws_dir / "legit.txt").write_text("hello", encoding="utf-8")
    (ws_dir / "leak.txt").symlink_to(outside)

    uploaded: list[str] = []

    async def fake_write_bytes(_settings: Settings, _team_id: str, rel: str, _data: bytes) -> None:
        uploaded.append(rel)
        return None

    with patch.object(cloud_workspace, "write_bytes", new=AsyncMock(side_effect=fake_write_bytes)):
        count = await cloud_workspace.sync_workspace_to_s3(Settings(), "team-1", str(ws_dir))

    assert count == 1
    assert uploaded == ["legit.txt"]


async def _async_return(val: _FakeSandbox) -> _FakeSandbox:
    return val
